"""Broadcasts for the panel.

Every write holds the row of the broadcast. So a draft cannot change under a sending
that starts in the same moment, and of two calls to send only one finds a draft.
"""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from apps.api.errors import ApiError
from apps.api.schemas import StrictSchema
from apps.broadcasts import audience, composer, services
from apps.broadcasts.models import Broadcast, BroadcastStatus
from apps.broadcasts.services import BroadcastError, Counters
from apps.broadcasts.views import _clicked
from apps.channels import policy as channel_policy
from apps.channels import whatsapp_templates
from apps.channels.models import ChannelConnection
from apps.common.shortcuts import get_scoped_object_or_404
from apps.contacts import conditions
from apps.contacts.models import Segment
from apps.flows.services import FlowPlanLimitError, latest_version
from apps.messaging.codes import Denial
from django.db import transaction
from django.http import Http404
from django.utils import timezone
from ninja import Field

from gateway import content
from gateway.conversations import clean, require_writable, writable
from gateway.workspaces import lock_workspace

__all__ = [
    "BroadcastIn",
    "cancel",
    "channel_out",
    "delete",
    "detail",
    "duplicate",
    "options",
    "preview",
    "save",
    "send",
]

#: Receipts still arrive for a while after the last message went out.
COUNTING_ON = timedelta(days=3)


class AudienceIn(StrictSchema):
    filter: dict[str, Any] | None = None
    segment: UUID | None = None


class BroadcastIn(AudienceIn):
    """Only what is given is changed. ``message`` and ``template`` replace each other."""

    name: str | None = Field(None, min_length=1, max_length=200)
    channel: UUID | None = None
    message: content.MessageIn | None = None
    template: content.TemplateIn | None = None
    message_tag: str | None = Field(None, max_length=64)
    #: ``null``: as soon as it is sent.
    send_at: datetime | None = None


def _locked(workspace: Any, pk: Any) -> Broadcast:
    row = Broadcast.objects.for_workspace(workspace).select_for_update().filter(pk=pk).first()
    if row is None:
        raise Http404("No such broadcast.")
    return row


def _channel(workspace: Any, pk: Any) -> ChannelConnection:
    row = get_scoped_object_or_404(ChannelConnection, workspace, pk=pk)
    require_writable(row)
    return row


def _audience(workspace: Any, payload: AudienceIn) -> tuple[dict[str, Any], Segment | None]:
    if payload.filter is not None and payload.segment is not None:
        raise ApiError("Send a filter or a segment, not both.", code="invalid_request", status=422)
    if payload.segment is not None:
        segment = get_scoped_object_or_404(Segment, workspace, pk=payload.segment)
        return segment.filter_json, segment
    return content.clean_json(payload.filter or {}), None


def save(workspace: Any, pk: Any, payload: BroadcastIn, *, user: Any) -> Broadcast:
    """Everything that was given is stored, or nothing is."""
    given = payload.model_fields_set
    if payload.message is not None and payload.template is not None:
        raise ApiError("Send a message or a template, not both.", code="invalid_request", status=422)
    name = clean(payload.name) if payload.name is not None else None
    if name == "" or (pk is None and (name is None or payload.channel is None)):
        raise ApiError("A broadcast needs a name and a channel.", code="invalid_request", status=422)
    with transaction.atomic():
        if pk is None:
            row = services.create_broadcast(
                workspace=workspace, name=name or "", connection=_channel(workspace, payload.channel), user=user
            )
        else:
            row = _locked(workspace, pk)
            if row.status != BroadcastStatus.DRAFT:
                raise ApiError("Only a draft can be changed.", code="not_draft", status=409)
            if name is not None:
                row.name = name
                row.save(update_fields=["name", "updated_at"])
            if payload.channel is not None and payload.channel != row.channel_connection_id:
                # This also drops the tag and the template: they belong to the old channel.
                services.set_channel(row, _channel(workspace, payload.channel))
                if payload.message is None and row.flow is not None:
                    content.check_platform(_config(row), row.platform)
        if payload.filter is not None or payload.segment is not None:
            document, segment = _audience(workspace, payload)
            services.set_audience(row, filter_json=document, segment=segment)
        if payload.message is not None:
            services.save_content(row, content.config_of(payload.message, platform=row.platform), user=user)
        if payload.template is not None:
            services.save_template(row, *content.approved(workspace, payload.template, row.channel_connection))
        if payload.message_tag is not None:
            tag = payload.message_tag.strip()
            if tag and tag not in composer.tag_choices(row.channel_connection)[0]:
                raise ApiError("This channel does not take this tag.", code="invalid_tag", status=422)
            services.set_tag(row, tag)
        if "send_at" in given:
            services.set_send_time(row, content.check_time(payload.send_at) if payload.send_at else None)
    return row


def send(workspace: Any, pk: Any, when: datetime | None) -> tuple[Broadcast, bool]:
    """Starts or schedules a draft. ``(broadcast, started)``.

    The status is what makes a repeated call harmless: it leaves ``draft`` once, under
    the lock, together with the one row in the queue.
    """
    with transaction.atomic():
        # An archive that runs now waits here, and then finds this broadcast to cancel.
        lock_workspace(workspace)
        row = _locked(workspace, pk)
        if row.status != BroadcastStatus.DRAFT:
            _require_repeat(row, when)
            return row, False
        if when is not None:
            content.check_time(when)
        _require_complete(row)
        try:
            services.set_send_time(row, when)
            services.schedule_broadcast(row, when=when)
        except FlowPlanLimitError as exc:
            raise ApiError(str(exc), code="plan_limit", status=409) from exc
        except BroadcastError as exc:
            raise _reason(row, exc) from exc
    return row, True


def _require_repeat(row: Broadcast, when: datetime | None) -> None:
    """The same call again gets the broadcast as it is. A call that wants something else is told so."""
    if row.status == BroadcastStatus.CANCELLED:
        raise ApiError("This broadcast was cancelled. Duplicate it.", code="cancelled", status=409)
    planned = row.scheduled_at
    if planned is not None and (planned != when if when else planned > timezone.now()):
        raise ApiError("This broadcast already has another time.", code="already_scheduled", status=409)


def _require_complete(row: Broadcast) -> None:
    require_writable(row.channel_connection)
    if row.flow_id is None and row.whatsapp_template_id is None:
        raise ApiError("Write a message first.", code="no_content", status=409)
    if not row.target_filter_json:
        raise ApiError("Choose who gets it.", code="no_audience", status=409)
    template = row.whatsapp_template_id
    if template and whatsapp_templates.sendable(template, row.channel_connection) is None:
        raise ApiError("The template is no longer approved.", code="template_not_approved", status=409)


def _reason(row: Broadcast, exc: BroadcastError) -> Exception:
    """Brightbean refuses with a sentence. The code comes from the count it decided on."""
    counts = audience.preview(row)
    tag, template = counts.needs(Denial.NEEDS_TAG.value), counts.needs(Denial.NEEDS_TEMPLATE.value)
    if not counts.total:
        return ApiError(str(exc), code="audience_empty", status=409)
    if tag:
        return ApiError(str(exc), code="needs_tag", status=409, people=tag)
    if template:
        return ApiError(str(exc), code="needs_template", status=409, people=template)
    if not counts.eligible:
        return ApiError(str(exc), code="nobody_reachable", status=409)
    return exc


def cancel(workspace: Any, pk: Any) -> Broadcast:
    with transaction.atomic():
        row = _locked(workspace, pk)
        if row.status == BroadcastStatus.CANCELLED:
            return row
        if not row.is_live:
            raise ApiError("There is nothing to cancel.", code="not_running", status=409)
        return services.cancel_broadcast(row)


def duplicate(workspace: Any, pk: Any, name: str | None, *, user: Any) -> Broadcast:
    with transaction.atomic():
        copy = services.duplicate_broadcast(_locked(workspace, pk), user=user)
        if name:
            copy.name = name
            copy.save(update_fields=["name", "updated_at"])
    return copy


def delete(workspace: Any, pk: Any) -> None:
    with transaction.atomic():
        row = _locked(workspace, pk)
        if row.is_live:
            raise ApiError("Cancel this broadcast first.", code="still_running", status=409)
        services.delete_broadcast(row)


def _reasons(skipped: dict[str, int]) -> list[dict[str, Any]]:
    return [
        {"code": code, "people": people} for code, people in sorted(skipped.items(), key=lambda row: (-row[1], row[0]))
    ]


def preview(workspace: Any, payload: Any) -> dict[str, Any]:
    """Who would get it now. Nothing is stored."""
    channel = _channel(workspace, payload.channel)
    document, _ = _audience(workspace, payload)
    if not document:
        raise ApiError("Send a filter or a segment.", code="invalid_request", status=422)
    conditions.validate(workspace, document)
    probe = Broadcast(workspace=workspace, channel_connection=channel, target_filter_json=document)
    if payload.message_tag:
        if payload.message_tag not in composer.tag_choices(channel)[0]:
            raise ApiError("This channel does not take this tag.", code="invalid_tag", status=422)
        probe.message_tag = payload.message_tag
    if payload.template is not None:
        probe.whatsapp_template = whatsapp_templates.sendable(payload.template, channel)
        if probe.whatsapp_template is None:
            raise ApiError("This template is not approved for this channel.", code="template_not_approved", status=409)
    found = audience.preview(probe)
    return {
        "total": found.total,
        "reachable": found.eligible,
        "skipped": [
            # Brightbean shows the address of somebody without a name. Nobody needs it here.
            {**row, "names": [name for name in found.samples.get(row["code"], []) if "@" not in name]}
            for row in _reasons(found.skipped)
        ],
    }


def options(workspace: Any) -> list[dict[str, Any]]:
    """What each channel can carry in a broadcast."""
    result = []
    for channel in composer.broadcastable_connections(workspace):
        config = composer.composer_config(workspace, channel)
        outside = channel_policy.policy_for(channel.platform).outside_window
        kinds = {"needs_template": "template", "blocked": "blocked"}
        result.append(
            {
                "channel": channel_out(channel),
                "ready": writable(channel),
                "blocks": ["text", *config["blocks"]],
                "max_text": config["max_text_len"],
                "max_buttons": config["max_buttons"],
                "max_quick_replies": config["max_quick_replies"],
                "url_buttons": config["allows_url_buttons"],
                "buttons_or_quick_replies": config["interaction_is_exclusive"],
                "window_hours": config["window_hours"],
                "outside_window": (kinds.get(str(outside), "tag") if config["has_window"] else "open"),
                "message_tags": config["tag_choices"],
                "message_tag_rules": config["tag_allowed_use_text"],
                "templates": config["templates"],
            }
        )
    return result


def channel_out(channel: ChannelConnection) -> dict[str, str]:
    return {"id": str(channel.pk), "platform": channel.platform, "name": channel.display_name}


def _config(row: Broadcast) -> dict[str, Any]:
    version = row.flow_version or (latest_version(row.flow) if row.flow else None)
    return services.node_config(version.graph_json) if version else {}


def counts(row: Broadcast, *, fresh: bool = False) -> Counters:
    """Brightbean stores the figures when it finishes. Receipts come later, so young ones are counted again."""
    settled = row.finished_at is not None and row.finished_at < timezone.now() - COUNTING_ON
    if row.status == BroadcastStatus.DRAFT or (settled and row.stats and not fresh):
        return Counters(**row.stats)
    return services.release_stats(row)


def _status(row: Broadcast) -> str:
    """Due and not picked up yet is on its way for a person, not planned."""
    due = row.status == BroadcastStatus.SCHEDULED and row.scheduled_at and row.scheduled_at <= timezone.now()
    return BroadcastStatus.SENDING if due else row.status


def summary(row: Broadcast, found: Counters | None = None) -> dict[str, Any]:
    found = found or counts(row)
    return {
        "id": str(row.pk),
        "name": row.name,
        "status": str(_status(row)),
        "channel": channel_out(row.channel_connection),
        "send_at": row.scheduled_at.isoformat() if row.scheduled_at else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "created_at": row.created_at.isoformat(),
        "people": found.queued,
        "counts": {
            "waiting": found.pending,
            "sent": found.sent,
            "delivered": found.delivered,
            "read": found.read,
            "failed": found.failed,
            "skipped": found.skipped,
            "cancelled": found.cancelled,
        },
    }


def detail(row: Broadcast) -> dict[str, Any]:
    found = counts(row, fresh=True)
    config = _config(row)
    template = row.whatsapp_template
    return {
        **summary(row, found),
        "send_time_chosen": row.send_time_chosen,
        "filter": row.target_filter_json or None,
        "segment": {"id": str(row.segment_id), "name": row.segment.name} if row.segment else None,
        "message": content.message_out(config) if config else None,
        "template": (
            {"id": str(template.pk), "name": template.name, "variables": row.template_variables} if template else None
        ),
        "message_tag": row.message_tag,
        "warnings": content.warnings_of(config, row.platform) if config else [],
        # While people are still being added, ``people`` is not yet the whole number.
        "expanding": row.is_live and services.fanout_outstanding(row),
        "skipped": _reasons(found.skips),
        "clicks": _clicked(row),
    }
