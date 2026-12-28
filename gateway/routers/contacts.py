"""Contacts, their tags and fields, and saved segments."""

import json
import logging
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from apps.api.errors import ApiError
from apps.api.schemas import ContactUpdate, StrictSchema
from apps.common.shortcuts import get_scoped_object_or_404
from apps.contacts import activity, erasure, filters, services
from apps.contacts.builder import builder_config
from apps.contacts.errors import ContactsError
from apps.contacts.models import Contact, ContactStatus, CustomField, CustomFieldValue, ErasureSource, Segment, Tag
from apps.flows.engine import FlowNotRunnableError, start_flow
from apps.flows.models import StartedBy
from apps.flows.triggers.entrypoints import connection_for_contact
from apps.messaging import services as messaging
from apps.messaging.models import ContactChannelIdentity, Conversation
from apps.queueing.locks import contact_lock
from django.db import transaction
from django.http import Http404
from ninja import Field, Query, Router, Status

from gateway import automations
from gateway.conversations import clean, person, require_writable
from gateway.models import Profile
from gateway.workspaces import bind

logger = logging.getLogger(__name__)

router = Router(tags=["contacts"])

PAGE = 50


class TagIn(StrictSchema):
    name: str = Field(min_length=1, max_length=100)


class ValueIn(StrictSchema):
    value: str | int | float | bool | None


class StartIn(StrictSchema):
    automation: str = Field(max_length=64)
    #: Where to write. Without it: the channel this person last wrote on.
    conversation: UUID | None = None


class SegmentIn(StrictSchema):
    name: str = Field(min_length=1, max_length=100)
    filter: dict[str, Any]


def _contact(request: Any, project: str, pk: UUID) -> Contact:
    contact = get_scoped_object_or_404(Contact, bind(request, project), pk=pk)
    if contact.status != ContactStatus.ACTIVE:
        raise Http404("No such contact.")
    return contact


def _row(contact: Contact, platforms: list[str]) -> dict[str, Any]:
    seen = contact.last_interaction_at
    return {
        **person(contact),
        "email": contact.email,
        "phone": contact.phone,
        "platforms": platforms,
        "tags": [{"id": str(tag.pk), "name": tag.name} for tag in contact.tags.all()],
        "last_active_at": seen.isoformat() if seen else None,
    }


def _value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value.isoformat() if hasattr(value, "isoformat") else value


def _detail(contact: Contact) -> dict[str, Any]:
    workspace = contact.workspace
    channels = activity.identities_for(contact)
    values = {
        row.field_id: row.value
        for row in CustomFieldValue.objects.for_workspace(workspace).filter(contact=contact).select_related("field")
    }
    running = activity.live_execution(contact)
    threads = Conversation.objects.for_workspace(workspace).filter(contact=contact).select_related("channel_connection")
    return {
        **_row(contact, list(dict.fromkeys(channel.platform for channel in channels))),
        "first_name": contact.first_name,
        "last_name": contact.last_name,
        "created_at": contact.created_at.isoformat(),
        "channels": [
            {
                "id": str(channel.identity.pk),
                "platform": channel.platform,
                "username": channel.username,
                "opted_in": channel.opt_in,
                "opted_out": channel.is_opted_out,
            }
            for channel in channels
        ],
        "conversations": [
            {"id": str(row.pk), "platform": row.channel_connection.platform, "state": row.state} for row in threads
        ],
        "fields": [
            {"id": str(field.pk), "name": field.name, "type": field.type, "value": _value(values.get(field.pk))}
            for field in CustomField.objects.for_workspace(workspace).order_by("name")
        ],
        "running": running.flow.name if running else None,
    }


@router.get("/projects/{project}/contacts", url_name="contacts", response=dict)
def list_contacts(
    request: Any,
    project: str,
    channel: Annotated[list[UUID], Query(default_factory=list)],
    tag: Annotated[list[UUID], Query(default_factory=list)],
    subscription: Annotated[list[Literal["subscribed", "opted_out"]], Query(default_factory=list)],
    q: str = "",
    segment: UUID | None = None,
    filter: str = "",
    sort: Literal["recent", "oldest", "name", "name_desc", "email", "created"] = "recent",
    offset: int = Query(0, ge=0, le=1_000_000),
) -> Any:
    """``filter`` is a condition document of ``GET /schema``. With ``segment`` it is not read."""
    workspace = bind(request, project)
    clean(q)
    # Brightbean reads exactly these names off the address, so list and segments always agree.
    rows, error = filters.contacts_for(workspace, filters.resolve_query(request, workspace))
    if error:
        raise ApiError(error, code="invalid_filter", status=422)
    page = list(rows.prefetch_related("tags")[offset : offset + PAGE])
    platforms = activity.platforms_for(page, workspace)
    total = rows.count()
    return {
        "data": [_row(contact, platforms.get(contact.pk, [])) for contact in page],
        "total": total,
        "next_offset": offset + PAGE if offset + PAGE < total else None,
    }


@router.get("/projects/{project}/contact-options", url_name="contact_options", response=dict)
def options(request: Any, project: str) -> Any:
    """Tags, fields, segments and the words a filter may use."""
    workspace = bind(request, project)
    config = builder_config(workspace)
    documents = dict(Segment.objects.for_workspace(workspace).values_list("pk", "filter_json"))
    return {
        "tags": [{"id": row["value"], "name": row["label"]} for row in config["tags"]],
        "fields": [{"id": row["value"], "name": row["label"], "type": row["type"]} for row in config["fields"]],
        "segments": [
            {"id": row["value"], "name": row["label"], "filter": documents[UUID(row["value"])]}
            for row in config["segments"]
        ],
        "sources": config["sources"],
        "vocabulary": json.loads(json.dumps(config["vocabulary"], default=_plain)),
    }


def _plain(value: Any) -> Any:
    return dict(value) if hasattr(value, "keys") else list(value)


@router.get("/projects/{project}/contacts/{uuid:contact}", url_name="contact", response=dict)
def get_contact(request: Any, project: str, contact: UUID) -> Any:
    return _detail(_contact(request, project, contact))


@router.patch("/projects/{project}/contacts/{uuid:contact}", url_name="contact_update", response=dict)
def update_contact(request: Any, project: str, contact: UUID, payload: ContactUpdate) -> Any:
    row = _contact(request, project, contact)
    services.update_contact(row, **payload.dict(exclude_unset=True))
    return _detail(row)


@router.post("/projects/{project}/contacts/{uuid:contact}/tags", url_name="contact_tag", response=dict)
def add_tag(request: Any, project: str, contact: UUID, payload: TagIn) -> Any:
    """By name; a new name makes a new tag."""
    row = _contact(request, project, contact)
    tag, _ = services.get_or_create_tag(row.workspace, payload.name)
    services.add_tag(row, tag)
    return _detail(row)


@router.delete("/projects/{project}/contacts/{uuid:contact}/tags/{uuid:tag}", url_name="contact_untag", response=dict)
def remove_tag(request: Any, project: str, contact: UUID, tag: UUID) -> Any:
    row = _contact(request, project, contact)
    services.remove_tag(row, get_scoped_object_or_404(Tag, row.workspace, pk=tag))
    return _detail(row)


@router.put("/projects/{project}/contacts/{uuid:contact}/fields/{uuid:field}", url_name="contact_field", response=dict)
def set_field(request: Any, project: str, contact: UUID, field: UUID, payload: ValueIn) -> Any:
    """``null`` empties the field."""
    row = _contact(request, project, contact)
    found = get_scoped_object_or_404(CustomField, row.workspace, pk=field)
    if payload.value is None:
        services.clear_field_value(row, found)
    else:
        services.set_field_value(row, found, payload.value)
    return _detail(row)


@router.post("/projects/{project}/contacts/{uuid:contact}/start", url_name="contact_start", response={202: dict})
def start(request: Any, project: str, contact: UUID, payload: StartIn) -> Any:
    """Starts an automation by hand. It takes the place of one that is running, and lifts a pause.

    Brightbean's own button names no channel, and a run without one sends nothing.
    """
    row = _contact(request, project, contact)
    flow = automations.get(row.workspace, payload.automation)
    if activity.startable_flow(row.workspace, flow.pk) is None:
        raise ApiError("This automation has never been switched on.", code="not_live", status=409)
    threads = Conversation.objects.for_workspace(row.workspace).filter(contact=row)
    if payload.conversation is not None:
        connection = get_scoped_object_or_404(
            Conversation, row.workspace, pk=payload.conversation, contact=row
        ).channel_connection
    else:
        connection = connection_for_contact(row)
    if connection is None:
        raise ApiError("There is no channel to write to this person.", code="no_channel", status=409)
    require_writable(connection)
    try:
        # The person first, then the conversation: the order the worker locks them in.
        with transaction.atomic(), contact_lock(row):
            for thread in threads.filter(channel_connection=connection, automation_paused_until__isnull=False):
                messaging.pause_automation(thread, None)
            start_flow(row, flow, started_by=StartedBy.stamp(StartedBy.MANUAL, request.user.pk), connection=connection)
    except FlowNotRunnableError as exc:
        raise ApiError(str(exc), code="not_live", status=409) from exc
    return Status(202, {"running": flow.name})


@router.post(
    "/projects/{project}/contacts/{uuid:contact}/channels/{uuid:identity}/opt-out",
    url_name="contact_opt_out",
    response=dict,
)
def opt_out(request: Any, project: str, contact: UUID, identity: UUID) -> Any:
    """Nothing is sent to this person on this channel any more, until they ask for it themselves."""
    row = _contact(request, project, contact)
    found = activity.identity_for(row, identity)
    if found is None:
        raise Http404("No such channel.")
    activity.opt_out(found)
    return _detail(row)


@router.delete("/projects/{project}/contacts/{uuid:contact}", url_name="contact_erase", response={204: None, 202: dict})
def erase(request: Any, project: str, contact: UUID) -> Any:
    """Erases the person with every message. It cannot be undone. 202: a long history, done in the background.

    Also for somebody already marked as deleted: that is how a stopped erasure is finished.
    """
    row = get_scoped_object_or_404(Contact, bind(request, project), pk=contact)
    for channel, address in (
        ContactChannelIdentity.objects.for_workspace(row.workspace)
        .filter(contact=row, channel_connection__isnull=False)
        .values_list("channel_connection_id", "platform_user_id")
    ):
        Profile.objects.filter(channel_id=channel, platform_user_id=address).delete()
    try:
        record = erasure.begin(row, source=ErasureSource.API, requested_by=request.user)
    except ContactsError:
        raise
    except Exception:
        # By now the person is hidden but still stored, and nobody could find them to
        # try again. Brightbean's worker repeats it until it is done.
        logger.exception("An erasure stopped halfway and goes to the worker.")
        record = erasure.begin(row, source=ErasureSource.API, requested_by=request.user, force_queue=True)
    return Status(204, None) if record.status == "done" else Status(202, {"status": record.status})


def _segment(row: Segment) -> dict[str, Any]:
    return {"id": str(row.pk), "name": row.name, "filter": row.filter_json}


@router.post("/projects/{project}/segments", url_name="segment_create", response={201: dict})
def create_segment(request: Any, project: str, payload: SegmentIn) -> Any:
    row = services.create_segment(bind(request, project), name=payload.name, filter_json=payload.filter)
    return Status(201, _segment(row))


@router.put("/projects/{project}/segments/{uuid:segment}", url_name="segment_update", response=dict)
def update_segment(request: Any, project: str, segment: UUID, payload: SegmentIn) -> Any:
    row = get_scoped_object_or_404(Segment, bind(request, project), pk=segment)
    return _segment(services.update_segment(row, name=payload.name, filter_json=payload.filter))


@router.delete("/projects/{project}/segments/{uuid:segment}", url_name="segment_delete", response={204: None})
def delete_segment(request: Any, project: str, segment: UUID) -> Any:
    get_scoped_object_or_404(Segment, bind(request, project), pk=segment).delete()
    return Status(204, None)
