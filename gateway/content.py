"""One message as the panel writes it, for a broadcast and for a step of a series.

The panel sends the parts of a ``send_message`` step and never sees the graph around
them. What Brightbean's composer simply does not offer is refused here.
"""

import json
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from apps.api.errors import ApiError
from apps.api.schemas import StrictSchema
from apps.broadcasts.services import content_graph
from apps.broadcasts.views import MAX_CONFIG_BYTES
from apps.channels import whatsapp_templates
from apps.channels.capabilities import capabilities_for
from apps.channels.models import WhatsAppTemplate, WhatsAppTemplateStatus
from apps.common.shortcuts import get_scoped_object_or_404
from apps.common.validators import is_renderable_url
from apps.flows.schema import validate_graph
from django.utils import timezone
from ninja import Field

__all__ = ["MessageIn", "TemplateIn", "approved", "check_time", "clean_json", "config_of", "message_out", "warnings_of"]

MAX_AHEAD = timedelta(days=365)
MEDIA = ("image", "audio", "video", "file")


class MessageIn(StrictSchema):
    """``blocks``, ``buttons`` and ``quick_replies`` of a ``send_message`` step in ``GET /schema``."""

    blocks: list[dict[str, Any]] = Field(min_length=1, max_length=20)
    buttons: list[dict[str, Any]] = Field([], max_length=20)
    quick_replies: list[dict[str, Any]] = Field([], max_length=20)


class TemplateIn(StrictSchema):
    id: UUID
    #: Slot to value: ``{"body.1": "{{first_name}}"}``.
    variables: dict[str, str] = Field({}, max_length=whatsapp_templates.MAX_SLOTS)


def clean_json(value: Any) -> Any:
    """The database takes no NUL character, and would say so with a 500."""
    if "\\u0000" in json.dumps(value, default=str):
        raise ApiError("The text contains a character that cannot be stored.", code="invalid_request", status=422)
    return value


def check_time(when: datetime) -> datetime:
    if timezone.is_naive(when):
        raise ApiError("The time needs a time zone.", code="invalid_request", status=422)
    if when <= timezone.now():
        raise ApiError("Pick a time in the future.", code="in_the_past", status=422)
    if when > timezone.now() + MAX_AHEAD:
        raise ApiError("Pick a time within a year.", code="too_far", status=422)
    return when


def config_of(message: MessageIn, *, platform: str = "") -> dict[str, Any]:
    """The step's config, checked. With ``platform`` also against what that channel carries."""
    config = clean_json({key: value for key, value in message.dict().items() if value})
    if len(json.dumps(config).encode("utf-8")) > MAX_CONFIG_BYTES:
        raise ApiError("The message is too large.", code="too_long", status=422)
    result = validate_graph(content_graph(config), platforms=(platform,) if platform else ())
    if not result.is_publishable:
        raise ApiError("The message is not valid.", code="invalid_message", status=422, validation=result.as_dict())
    for block in config["blocks"]:
        # Brightbean's media library is not open to the panel, so an id would name nothing.
        if block["type"] in MEDIA and not (
            "media_id" not in block and block["url"].startswith("https://") and is_renderable_url(block["url"])
        ):
            raise ApiError("The address of a file must start with https://.", code="invalid_request", status=422)
    if platform:
        check_platform(config, platform)
    return config


def check_platform(config: dict[str, Any], platform: str) -> None:
    caps = capabilities_for(platform)
    for block in config["blocks"]:
        if block["type"] != "text" and not caps.supports_block(block["type"]):
            raise ApiError("This channel cannot carry this file.", code="file_not_supported", status=422)
        if caps.max_text_len and len(block.get("text", "")) > caps.max_text_len:
            raise ApiError("The text is too long for this channel.", code="too_long", status=422, max=caps.max_text_len)


def warnings_of(config: dict[str, Any], platform: str = "") -> list[Any]:
    result = validate_graph(content_graph(config), platforms=(platform,) if platform else ())
    return list(result.as_dict().get("warnings", []))


def message_out(config: dict[str, Any]) -> dict[str, Any]:
    return {key: config.get(key, []) for key in ("blocks", "buttons", "quick_replies")}


def approved(workspace: Any, payload: TemplateIn, connection: Any = None) -> tuple[WhatsAppTemplate, dict[str, str]]:
    """An approved template with a value for each of its slots and nothing beyond them."""
    template = get_scoped_object_or_404(WhatsAppTemplate, workspace, pk=payload.id)
    if template.status != WhatsAppTemplateStatus.APPROVED or (
        connection is not None and template.channel_connection_id != connection.pk
    ):
        raise ApiError("This template is not approved for this channel.", code="template_not_approved", status=409)
    values = clean_json(payload.variables)
    slots = whatsapp_templates.slots_for(template)
    missing = [slot for slot in slots if not values.get(slot, "").strip()]
    if missing:
        raise ApiError("The template needs more values.", code="missing_variables", status=422, slots=missing)
    return template, {slot: values[slot] for slot in slots}
