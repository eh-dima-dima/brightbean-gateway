"""People of the panel, and what they do with a conversation: assign, label, remind, rule."""

from datetime import datetime
from typing import Any
from uuid import UUID

from apps.api.errors import ApiError
from apps.api.schemas import StrictSchema
from apps.common.shortcuts import get_scoped_object_or_404
from apps.inbox import services
from apps.inbox.models import MAX_REMINDER_NOTE_CHARS, ConversationLabel, InboxRule
from ninja import Field, Query, Router, Status

from gateway import conversations, rules, team
from gateway.content import check_time
from gateway.routers.inbox import _conversation
from gateway.workspaces import bind

router = Router(tags=["team"])

PAGE = 50
COLOR = r"^#[0-9a-fA-F]{6}$"


class PanelPersonIn(StrictSchema):
    key: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    name: str = Field(min_length=1, max_length=255)


class PeopleIn(StrictSchema):
    people: list[PanelPersonIn] = Field(max_length=200)


class AssigneeIn(StrictSchema):
    person: str | None = Field(max_length=64)


class LabelIn(StrictSchema):
    name: str = Field(min_length=1, max_length=60)
    color: str = Field(pattern=COLOR)


class LabelPatch(StrictSchema):
    name: str | None = Field(None, min_length=1, max_length=60)
    color: str | None = Field(None, pattern=COLOR)


class ReminderIn(StrictSchema):
    token: UUID
    person: str = Field(max_length=64)
    at: datetime
    note: str = Field("", max_length=MAX_REMINDER_NOTE_CHARS)


class OrderIn(StrictSchema):
    ids: list[UUID] = Field(max_length=1000)


@router.put("/projects/{project}/people", url_name="people", response=dict)
def set_people(request: Any, project: str, payload: PeopleIn) -> Any:
    """The whole list. Who is missing from it loses conversations, waiting reminders and places in rules."""
    workspace = bind(request, project)
    wanted = {entry.key: conversations.clean(entry.name) for entry in payload.people}
    if len(wanted) != len(payload.people) or team.UNASSIGNED in wanted or not all(wanted.values()):
        raise ApiError("Every person needs a name and a key of their own.", code="invalid_request", status=422)
    return {"data": team.set_people(workspace, wanted)}


@router.put("/projects/{project}/conversations/{uuid:conversation}/assignee", url_name="assignee", response=dict)
def assign(request: Any, project: str, conversation: UUID, payload: AssigneeIn) -> Any:
    row = _conversation(request, project, conversation)
    team.assign(row, payload.person)
    return {"assignee": team.assignee_out(row)}


def _labels(row: Any) -> dict[str, Any]:
    return {"labels": team.marks(row.workspace, [row])[row.pk]["labels"]}


@router.put(
    "/projects/{project}/conversations/{uuid:conversation}/labels/{uuid:label}", url_name="label_add", response=dict
)
def add_label(request: Any, project: str, conversation: UUID, label: UUID) -> Any:
    row = _conversation(request, project, conversation)
    team.add_label(row, get_scoped_object_or_404(ConversationLabel, row.workspace, pk=label))
    return _labels(row)


@router.delete(
    "/projects/{project}/conversations/{uuid:conversation}/labels/{uuid:label}", url_name="label_remove", response=dict
)
def remove_label(request: Any, project: str, conversation: UUID, label: UUID) -> Any:
    row = _conversation(request, project, conversation)
    services.remove_label(row, get_scoped_object_or_404(ConversationLabel, row.workspace, pk=label))
    return _labels(row)


@router.post("/projects/{project}/conversations/{uuid:conversation}/reminders", url_name="remind", response={201: dict})
def remind(request: Any, project: str, conversation: UUID, payload: ReminderIn) -> Any:
    row = _conversation(request, project, conversation)
    check_time(payload.at)
    made = team.remind(
        row, token=payload.token, person=payload.person, at=payload.at, note=payload.note, by=request.user
    )
    return Status(201, team.reminder_out(made, team.people_by_user(row.workspace)))


@router.get("/projects/{project}/reminders", url_name="reminders", response=dict)
def reminders(request: Any, project: str, person: str | None = None, offset: int = Query(0, ge=0, le=1_000_000)) -> Any:
    workspace = bind(request, project)
    who = team.person_named(workspace, person) if person is not None else None
    rows = team.reminders_for(workspace, person=who)
    page = list(
        rows.select_related("conversation__contact", "conversation__channel_connection")[offset : offset + PAGE + 1]
    )
    people = team.people_by_user(workspace)
    return {
        "data": [
            {
                **team.reminder_out(row, people),
                "conversation": {
                    "id": str(row.conversation_id),
                    "contact": conversations.person(row.conversation.contact),
                    "channel": conversations.channel(row.conversation),
                },
            }
            for row in page[:PAGE]
        ],
        "due": rows.filter(place=0).count(),
        "next_offset": offset + PAGE if len(page) > PAGE else None,
    }


@router.delete("/projects/{project}/reminders/{uuid:reminder}", url_name="reminder_delete", response={204: None})
def cancel_reminder(request: Any, project: str, reminder: UUID) -> Any:
    """Cancels a waiting one or puts away a due one."""
    team.cancel_reminder(bind(request, project), reminder)
    return Status(204, None)


# ----- labels -----


@router.get("/projects/{project}/labels", url_name="labels", response=dict)
def labels(request: Any, project: str) -> Any:
    return {"data": team.labels_with_counts(bind(request, project))}


def _label(workspace: Any, pk: UUID) -> dict[str, Any]:
    return next(row for row in team.labels_with_counts(workspace) if row["id"] == str(pk))


@router.post("/projects/{project}/labels", url_name="label_create", response={201: dict})
def create_label(request: Any, project: str, payload: LabelIn) -> Any:
    workspace = bind(request, project)
    made = team.save_label(workspace, None, name=payload.name, color=payload.color)
    return Status(201, _label(workspace, made.pk))


@router.patch("/projects/{project}/labels/{uuid:label}", url_name="label_update", response=dict)
def update_label(request: Any, project: str, label: UUID, payload: LabelPatch) -> Any:
    workspace = bind(request, project)
    row = get_scoped_object_or_404(ConversationLabel, workspace, pk=label)
    team.save_label(workspace, row, name=payload.name, color=payload.color)
    return _label(workspace, label)


@router.delete("/projects/{project}/labels/{uuid:label}", url_name="label_delete", response={204: None})
def delete_label(request: Any, project: str, label: UUID) -> Any:
    team.delete_label(get_scoped_object_or_404(ConversationLabel, bind(request, project), pk=label))
    return Status(204, None)


# ----- rules -----


def _all(workspace: Any) -> dict[str, Any]:
    rows = InboxRule.objects.for_workspace(workspace).order_by("priority", "name")
    return {"data": rules.rules_out(workspace, list(rows))}


@router.get("/projects/{project}/rules", url_name="rules", response=dict)
def list_rules(request: Any, project: str) -> Any:
    return _all(bind(request, project))


@router.post("/projects/{project}/rules", url_name="rule_create", response={201: dict})
def create_rule(request: Any, project: str, payload: rules.RuleIn) -> Any:
    workspace = bind(request, project)
    return Status(201, rules.rule_out(workspace, rules.save(workspace, None, payload)))


@router.post("/projects/{project}/rules/order", url_name="rule_order", response=dict)
def order_rules(request: Any, project: str, payload: OrderIn) -> Any:
    """Rules the list does not name follow in the order they had."""
    workspace = bind(request, project)
    services.reorder_rules(workspace, [str(pk) for pk in payload.ids])
    return _all(workspace)


@router.post("/projects/{project}/rules/test", url_name="rule_test", response=dict)
def test_rule(request: Any, project: str, payload: rules.TestIn) -> Any:
    return rules.test(bind(request, project), payload.conditions)


@router.put("/projects/{project}/rules/{uuid:rule}", url_name="rule_update", response=dict)
def update_rule(request: Any, project: str, rule: UUID, payload: rules.RuleIn) -> Any:
    workspace = bind(request, project)
    get_scoped_object_or_404(InboxRule, workspace, pk=rule)
    return rules.rule_out(workspace, rules.save(workspace, rule, payload))


@router.delete("/projects/{project}/rules/{uuid:rule}", url_name="rule_delete", response={204: None})
def delete_rule(request: Any, project: str, rule: UUID) -> Any:
    get_scoped_object_or_404(InboxRule, bind(request, project), pk=rule).delete()
    return Status(204, None)
