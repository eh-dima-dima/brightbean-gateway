"""Rules for incoming messages, in the panel's words. Brightbean checks and applies them."""

from typing import Any, Literal
from uuid import UUID

from apps.api.errors import ApiError
from apps.api.schemas import StrictSchema
from apps.billing.entitlements import PlanLimitError, check_can_activate_automation, organization_locked
from apps.channels.models import ChannelConnection
from apps.contacts import conditions
from apps.contacts.models import ContactStatus
from apps.flows.triggers.schema import MAX_KEYWORD_CHARS, MAX_KEYWORDS
from apps.inbox import rendering, selectors
from apps.inbox import rules as engine
from apps.inbox.models import ConversationLabel, InboxRule
from apps.inbox.services import PRIORITY_STEP
from django.db import transaction
from django.db.models import Max
from ninja import Field

from gateway import team
from gateway.content import clean_json
from gateway.conversations import clean, person
from gateway.workspaces import lock_workspace

__all__ = ["RuleIn", "TestIn", "rule_out", "save", "test"]

EXAMPLES = 5


class WordIn(StrictSchema):
    text: str = Field(min_length=1, max_length=MAX_KEYWORD_CHARS)
    mode: Literal["contains", "exact", "any_word"] = "contains"


class ConditionsIn(StrictSchema):
    channels: list[UUID] = Field([], max_length=engine.MAX_CONNECTIONS)
    words: list[WordIn] = Field([], max_length=MAX_KEYWORDS)
    contact: dict[str, Any] | None = None


class ActionsIn(StrictSchema):
    labels: list[UUID] = Field([], max_length=engine.MAX_ACTIONS - 2)
    person: str | None = Field(None, max_length=64)
    done: bool = False


class RuleIn(StrictSchema):
    name: str = Field(min_length=1, max_length=120)
    enabled: bool = True
    conditions: ConditionsIn
    actions: ActionsIn


class TestIn(StrictSchema):
    conditions: ConditionsIn


def _conditions(workspace: Any, given: ConditionsIn) -> dict[str, Any]:
    document: dict[str, Any] = {}
    channels = {str(pk) for pk in given.channels}
    if channels:
        known = ChannelConnection.objects.for_workspace(workspace).filter(pk__in=channels).count()
        if known != len(channels):
            raise ApiError("No such channel.", code="unknown_channel", status=422)
        document["channel"] = {"connection_ids": sorted(channels)}
    words = [{"text": clean(word.text), "mode": word.mode} for word in given.words]
    if not all(word["text"] for word in words):
        raise ApiError("A word is empty.", code="blank_word", status=422)
    if words:
        document["keywords"] = words
    # A filter without a line fits everybody, which is no condition at all.
    if given.contact and given.contact.get("rules") != []:
        document["contact"] = clean_json(given.contact)
    if not document:
        raise ApiError("A rule needs at least one condition.", code="no_conditions", status=422)
    try:
        return engine.validate_condition(workspace, document)
    except conditions.ConditionError as exc:
        raise ApiError(str(exc), code="invalid_filter", status=422) from exc
    except engine.RuleValidationError as exc:
        raise ApiError(str(exc), code="invalid_request", status=422) from exc


def _actions(workspace: Any, given: ActionsIn) -> list[dict[str, Any]]:
    labels = list(dict.fromkeys(str(pk) for pk in given.labels))
    if ConversationLabel.objects.for_workspace(workspace).filter(pk__in=labels).count() != len(labels):
        raise ApiError("No such label.", code="unknown_label", status=422)
    actions: list[dict[str, Any]] = [{"type": "add_label", "label_id": pk} for pk in labels]
    if given.person is not None:
        user = team.person_named(workspace, given.person).user_id
        actions.append({"type": "assign_to_member", "user_id": str(user)})
    if given.done:
        actions.append({"type": "mark_done"})
    if not actions:
        raise ApiError("A rule needs at least one action.", code="no_actions", status=422)
    return engine.validate_actions(workspace, actions)


def save(workspace: Any, pk: UUID | None, payload: RuleIn) -> InboxRule:
    name = clean(payload.name)
    if not name:
        raise ApiError("A rule needs a name.", code="invalid_request", status=422)
    with transaction.atomic():
        # A label or a person cannot disappear between the check and the write.
        lock_workspace(workspace)
        rows = InboxRule.objects.for_workspace(workspace)
        if pk is None:
            top = rows.aggregate(top=Max("priority"))["top"]
            rule = InboxRule(workspace=workspace, enabled=False, priority=0 if top is None else top + PRIORITY_STEP)
        else:
            rule = rows.get(pk=pk)
        enabling = payload.enabled and not rule.enabled
        rule.name = name
        rule.condition_json = _conditions(workspace, payload.conditions)
        rule.actions_json = _actions(workspace, payload.actions)
        rule.enabled = payload.enabled
        if enabling:
            with organization_locked(workspace.organization):
                try:
                    check_can_activate_automation(workspace.organization)
                except PlanLimitError as exc:
                    raise ApiError(str(exc), code="plan_limit", status=409) from exc
                rule.save()
        else:
            rule.save()
    return rule


def rules_out(workspace: Any, rows: list[InboxRule]) -> list[dict[str, Any]]:
    people = team.people_by_user(workspace)
    by_id = {str(user): entry["key"] for user, entry in people.items()}
    channels = {str(pk) for pk in ChannelConnection.objects.for_workspace(workspace).values_list("pk", flat=True)}
    labels = {str(pk) for pk in ConversationLabel.objects.for_workspace(workspace).values_list("pk", flat=True)}
    return [_out(workspace, row, by_id, channels, labels) for row in rows]


def rule_out(workspace: Any, row: InboxRule) -> dict[str, Any]:
    return rules_out(workspace, [row])[0]


def _out(workspace: Any, row: InboxRule, people: dict[str, str], channels: set[str], labels: set[str]) -> Any:
    document = row.condition_json
    wanted = document.get("channel", {}).get("connection_ids", [])
    contact = document.get("contact")
    warnings = []
    if set(wanted) - channels:
        warnings.append("unknown_channel")
    if contact:
        try:
            conditions.validate(workspace, contact)
        except conditions.ConditionError:
            warnings.append("unreadable_filter")
    actions = row.actions_json
    return {
        "id": str(row.pk),
        "name": row.name,
        "enabled": row.enabled,
        "conditions": {"channels": wanted, "words": document.get("keywords", []), "contact": contact},
        "actions": {
            "labels": [entry["label_id"] for entry in actions if entry.get("label_id") in labels],
            "person": next((people[entry["user_id"]] for entry in actions if entry.get("user_id") in people), None),
            "done": any(entry["type"] == "mark_done" for entry in actions),
        },
        "warnings": warnings,
    }


def test(workspace: Any, given: ConditionsIn) -> dict[str, Any]:
    """Against the last incoming messages, with what is known of the people today."""
    found, checked = selectors.dry_run(workspace, _conditions(workspace, given))
    shown = [entry for entry in found if entry.conversation.contact.status == ContactStatus.ACTIVE][:EXAMPLES]
    return {
        "checked": checked,
        "matched": len(found),
        "examples": [
            {
                "contact": person(entry.conversation.contact),
                "text": rendering.preview_of(entry),
                "at": entry.created_at.isoformat(),
            }
            for entry in shown
        ],
    }
