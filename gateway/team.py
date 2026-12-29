"""Who of the panel looks after a conversation: people, labels and reminders.

Brightbean only assigns to its own users, and its rules do too. So everybody the panel
names gets a silent user here: no address that exists, no password, no mail, and no seat
in the organization, only a place in this one workspace.
"""

from typing import Any
from uuid import UUID, uuid4

from apps.accounts.models import User
from apps.api.errors import ApiError
from apps.contacts.models import ContactStatus
from apps.inbox import selectors, services
from apps.inbox.models import (
    MAX_LABELS_PER_CONVERSATION,
    ConversationLabel,
    ConversationLabelLink,
    DeferredStatus,
    InboxReminder,
    InboxRule,
)
from apps.members.models import WorkspaceMembership
from apps.members.roles import WorkspaceRole
from apps.messaging import services as messaging
from apps.messaging.models import Conversation
from apps.notifications.models import NotificationSetting
from apps.queueing.locks import contact_lock
from apps.queueing.models import ActionStatus
from django.db import transaction
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.http import Http404
from django.utils import timezone

from gateway import conversations
from gateway.models import Person
from gateway.workspaces import lock_workspace

__all__ = [
    "UNASSIGNED",
    "add_label",
    "assign",
    "assignee_out",
    "cancel_reminder",
    "delete_label",
    "labels_with_counts",
    "marks",
    "people_by_user",
    "person_named",
    "reminder_out",
    "reminders_for",
    "remind",
    "save_label",
    "set_people",
]

UNASSIGNED = "none"


# ----- people -----


def person_named(workspace: Any, key: str) -> Person:
    row = Person.objects.for_workspace(workspace).select_related("user").filter(key=key).first()
    if row is None:
        raise ApiError("No such person.", code="unknown_person", status=422)
    return row


def people_by_user(workspace: Any) -> dict[Any, dict[str, str]]:
    rows = Person.objects.for_workspace(workspace).select_related("user")
    return {row.user_id: {"key": row.key, "name": row.user.name} for row in rows}


def set_people(workspace: Any, wanted: dict[str, str]) -> list[dict[str, str]]:
    with transaction.atomic():
        _hold_reminded(workspace, set(wanted))
        lock_workspace(workspace)
        current = {row.key: row for row in Person.objects.for_workspace(workspace).select_related("user")}
        gone = [row for key, row in current.items() if key not in wanted]
        if gone:
            _remove(workspace, gone)
        for key, name in wanted.items():
            row = current.get(key)
            if row is None:
                user = User.objects.create_user(f"panel-{uuid4().hex}@management.invalid", name=name)
                NotificationSetting.objects.create(user=user, email_enabled=False)
                WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role=WorkspaceRole.AGENT)
                Person.objects.create(workspace=workspace, key=key, user=user)
            elif row.user.name != name:
                row.user.name = name
                row.user.save(update_fields=["name", "updated_at"])
    return [{"key": key, "name": name} for key, name in wanted.items()]


def _pending(workspace: Any, users: Any) -> Any:
    return InboxReminder.objects.for_workspace(workspace).filter(recipient_id__in=users, status=DeferredStatus.PENDING)


def _hold_reminded(workspace: Any, staying: set[str]) -> None:
    """Brightbean's worker sends a reminder under the contact's lock, and that one comes before the workspace."""
    leaving = Person.objects.for_workspace(workspace).exclude(key__in=staying).values("user_id")
    for contact in sorted(set(_pending(workspace, leaving).values_list("conversation__contact_id", flat=True))):
        with contact_lock(contact):  # held until the end of the transaction
            pass


def _remove(workspace: Any, gone: list[Person]) -> None:
    users = [row.user_id for row in gone]
    for reminder in _pending(workspace, users):
        services.cancel_reminder(reminder)
    names = {str(user) for user in users}
    drop_actions(workspace, lambda action: action.get("user_id") in names)
    # Takes the place in the workspace and the reminders along; their conversations have nobody.
    User.objects.filter(pk__in=users).delete()


def drop_actions(workspace: Any, unwanted: Any) -> None:
    """Take actions out of every rule. A rule with none left is switched off, not deleted."""
    for rule in InboxRule.objects.for_workspace(workspace).select_for_update():
        kept = [action for action in rule.actions_json if not unwanted(action)]
        if len(kept) != len(rule.actions_json):
            rule.actions_json = kept
            rule.enabled = rule.enabled and bool(kept)
            rule.save(update_fields=["actions_json", "enabled", "updated_at"])


# ----- what a conversation shows -----


def label_out(label: ConversationLabel) -> dict[str, str]:
    return {"id": str(label.pk), "name": label.name, "color": label.color}


def marks(workspace: Any, rows: list[Conversation]) -> dict[Any, dict[str, Any]]:
    """``assignee`` and ``labels`` of each conversation, in two queries."""
    people = people_by_user(workspace)
    labels = selectors.labels_by_conversation(workspace, rows)
    return {
        row.pk: {
            "assignee": people.get(row.assignee_id),
            "labels": [label_out(label) for label in labels.get(row.pk, [])],
        }
        for row in rows
    }


def assignee_out(row: Conversation) -> dict[str, str] | None:
    return people_by_user(row.workspace).get(row.assignee_id)


def assign(row: Conversation, key: str | None) -> None:
    # The contact first, as everywhere: a rule at work on a message is through before, or steps aside.
    with transaction.atomic(), contact_lock(row.contact_id):
        # Against the person being removed from the project at this moment.
        lock_workspace(row.workspace)
        messaging.assign_conversation(row, person_named(row.workspace, key).user if key is not None else None)


# ----- labels -----


def save_label(workspace: Any, row: ConversationLabel | None, *, name: str | None, color: str | None) -> Any:
    name = conversations.clean(name if name is not None else row.name if row else "")
    if not name:
        raise ApiError("A label needs a name.", code="invalid_request", status=422)
    with transaction.atomic():
        lock_workspace(workspace)
        others = ConversationLabel.objects.for_workspace(workspace).filter(name__iexact=name)
        if others.exclude(pk=row.pk if row else None).exists():
            raise ApiError("There is a label with this name.", code="name_taken", status=409)
        if row is None:
            return services.create_label(workspace, name=name, color=color or "")
        return services.update_label(row, name=name, color=color or row.color)


def delete_label(label: ConversationLabel) -> None:
    pk = str(label.pk)
    with transaction.atomic():
        lock_workspace(label.workspace)
        drop_actions(label.workspace, lambda action: action.get("label_id") == pk)
        label.delete()


def add_label(row: Conversation, label: ConversationLabel) -> None:
    with transaction.atomic():
        Conversation.objects.for_workspace(row.workspace_id).select_for_update(no_key=True).get(pk=row.pk)
        links = ConversationLabelLink.objects.for_workspace(row.workspace_id).filter(conversation=row)
        if links.filter(label=label).exists():
            return
        if links.count() >= MAX_LABELS_PER_CONVERSATION:
            raise ApiError(
                "This conversation has too many labels.",
                code="too_many_labels",
                status=409,
                max=MAX_LABELS_PER_CONVERSATION,
            )
        services.apply_label(row, label)


# ----- reminders -----


def reminders_for(workspace: Any, *, conversation: Any = None, person: Person | None = None) -> Any:
    """Waiting and due, due first. Due is a matter of the clock, not of Brightbean's worker."""
    now = timezone.now()
    rows = InboxReminder.objects.for_workspace(workspace).filter(
        Q(status=DeferredStatus.SENT)
        | Q(status=DeferredStatus.PENDING, action__isnull=False) & ~Q(action__status=ActionStatus.CANCELLED),
        conversation__contact__status=ContactStatus.ACTIVE,
    )
    if conversation is not None:
        rows = rows.filter(conversation=conversation)
    if person is not None:
        rows = rows.filter(recipient=person.user)
    order = Case(When(is_due(now), then=Value(0)), default=Value(1), output_field=IntegerField())
    return rows.annotate(place=order).order_by("place", "remind_at", "pk")


def is_due(now: Any) -> Q:
    return Q(status=DeferredStatus.SENT) | Q(remind_at__lte=now)


def reminder_out(row: InboxReminder, people: dict[Any, dict[str, str]]) -> dict[str, Any]:
    due = row.status == DeferredStatus.SENT or row.remind_at <= timezone.now()
    return {
        "id": str(row.pk),
        "person": people.get(row.recipient_id),
        "note": row.note,
        "at": row.remind_at.isoformat(),
        "status": "due" if due else "waiting",
    }


def remind(row: Conversation, *, token: UUID, person: str, at: Any, note: str, by: User) -> InboxReminder:
    note = conversations.clean(note)
    # Together: a reminder stored without its place in the queue would never come.
    with transaction.atomic():
        lock_workspace(row.workspace)
        made = services.schedule_reminder(
            row,
            recipient=person_named(row.workspace, person).user,
            remind_at=at,
            note=note,
            created_by=by,
            compose_token=token.hex,
        )
    if made.status not in {DeferredStatus.PENDING, DeferredStatus.SENT}:
        raise ApiError("This reminder was already cancelled.", code="cancelled", status=409)
    return made


def cancel_reminder(workspace: Any, pk: UUID) -> None:
    rows = InboxReminder.objects.for_workspace(workspace).filter(pk=pk)
    contact = rows.values_list("conversation__contact_id", flat=True).first()
    if contact is None:
        raise Http404("No such reminder.")
    with transaction.atomic(), contact_lock(contact):
        row = rows.select_for_update().first()
        if row is None:
            raise Http404("No such reminder.")
        if row.status == DeferredStatus.SENT:
            row.status = DeferredStatus.DISMISSED
            row.save(update_fields=["status", "updated_at"])
        elif not services.cancel_reminder(row):
            raise Http404("No such reminder.")


def labels_with_counts(workspace: Any) -> list[dict[str, Any]]:
    rows = ConversationLabel.objects.for_workspace(workspace).annotate(
        total=Count("links", filter=Q(links__conversation__contact__status=ContactStatus.ACTIVE))
    )
    return [{**label_out(row), "conversations": row.total} for row in rows.order_by("name")]
