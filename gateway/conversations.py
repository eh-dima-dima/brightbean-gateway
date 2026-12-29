"""What the panel is shown of a conversation, and the message it sends.

Every value a stranger can influence comes out of Brightbean's own
``apps.inbox.rendering``, which refuses unsafe addresses. The panel gets codes
beside the sentences, so it can say them in its own language.
"""

from datetime import UTC, datetime
from typing import Any

from apps.api.errors import ApiError
from apps.channels.capabilities import capabilities_for
from apps.channels.events import MediaBlock, OutboundMessage, TextBlock
from apps.channels.models import ConnectionStatus
from apps.common.validators import is_renderable_url
from apps.inbox import rendering, selectors
from apps.messaging.codes import Denial
from apps.messaging.compliance import Allowed, can_send
from apps.messaging.models import ContactChannelIdentity, Conversation, Message, MessageSource, MessageStatus
from django.utils import timezone

__all__ = [
    "FOREVER",
    "MAX_TEXT",
    "channel",
    "clean",
    "compose",
    "message",
    "person",
    "require_writable",
    "row",
    "thread",
]

#: Brightbean's own limit of its reply box.
MAX_TEXT = 8000
#: "Until a person switches it on again". Brightbean only knows pauses with an end.
FOREVER = datetime(9000, 1, 1, tzinfo=UTC)
CHANNEL_OFF = "channel_off"


def person(contact: Any) -> dict[str, Any]:
    """Without a name the panel says it in its own words, so nothing is made up here."""
    return {"id": str(contact.pk), "name": f"{contact.first_name} {contact.last_name}".strip()}


def _pause(conversation: Conversation) -> dict[str, Any]:
    until = conversation.automation_paused_until
    if until is None or until <= timezone.now():
        return {"paused": False, "paused_until": None}
    return {"paused": True, "paused_until": None if until >= FOREVER else until.isoformat()}


def channel(conversation: Conversation) -> dict[str, str]:
    return {
        "id": str(conversation.channel_connection_id),
        "platform": conversation.channel_connection.platform,
        "name": conversation.channel_connection.display_name,
    }


def row(conversation: Conversation, last: Message | None) -> dict[str, Any]:
    moment = conversation.last_message_at
    return {
        "id": str(conversation.pk),
        "contact": person(conversation.contact),
        "channel": channel(conversation),
        "state": conversation.state,
        "last_message_at": moment.isoformat() if moment else None,
        "preview": rendering.preview_of(last) if last else "",
        "preview_note": bool(last and last.internal),
        "preview_out": bool(last and last.direction == "out"),
        "unread": bool(getattr(conversation, "unread", False)),
    }


def _button(button: Any) -> dict[str, str]:
    return {"label": button.label, "url": button.url}


def _card(card: Any) -> dict[str, Any]:
    return {
        "title": card.title,
        "subtitle": card.subtitle,
        "image_url": card.image_url,
        "url": card.url,
        "buttons": [_button(button) for button in card.buttons],
    }


def _part(part: Any, index: int, redacted: bool) -> dict[str, Any]:
    if part.kind == "text":
        return {"type": "text", "text": part.text}
    if part.kind == "card":
        return {"type": "card", **_card(part)}
    if part.kind == "gallery":
        return {"type": "gallery", "cards": [_card(card) for card in part.cards]}
    if part.kind == "tombstone":
        return {"type": "deleted" if redacted else "unsupported"}
    kind = {"image": "image", "media": "image"}.get(part.kind) or part.media_kind
    # A relative address is Brightbean's own page for a file only it may fetch.
    # ``held`` tells the panel to ask for it at …/messages/{id}/media/{index}.
    held = part.url.startswith("/")
    return {"type": kind, "url": "" if held else part.url, "held": held, "index": index, "caption": part.caption}


def message(entry: Message, automation: str = "") -> dict[str, Any]:
    shown = rendering.render_message(entry)
    return {
        "id": str(entry.pk),
        "direction": entry.direction,
        "note": entry.internal,
        "source": entry.source,
        "automation": automation,
        "status": entry.status,
        "error": entry.error.split(":", 1)[0],
        "created_at": entry.created_at.isoformat(),
        "parts": [_part(part, index, shown.is_deleted) for index, part in enumerate(shown.parts)],
        "buttons": [_button(button) for button in (*shown.buttons, *shown.quick_replies)],
        "can_retry": shown.can_retry and entry.source == MessageSource.AGENT,
    }


def writable(channel: Any) -> bool:
    """Brightbean itself would still send on a channel the panel switched off."""
    return channel.status == ConnectionStatus.ACTIVE


def require_writable(channel: Any) -> None:
    if not writable(channel):
        raise ApiError("This channel is switched off or needs a new sign-in.", code=CHANNEL_OFF, status=409)


def clean(text: str) -> str:
    """The database takes no NUL character, and would say so with a 500."""
    if "\x00" in text:
        raise ApiError("The text contains a character that cannot be stored.", code="invalid_request", status=422)
    return text.strip()


def _reply(conversation: Conversation) -> dict[str, Any]:
    """Whether an answer would go out now. Brightbean decides again while sending."""
    identity = (
        ContactChannelIdentity.objects.for_workspace(conversation.workspace_id)
        .filter(contact_id=conversation.contact_id, channel_connection_id=conversation.channel_connection_id)
        .first()
    )
    if not writable(conversation.channel_connection):
        return {"allowed": False, "code": CHANNEL_OFF, "until": None}
    if identity is None:
        return {"allowed": False, "code": Denial.NO_IDENTITY.value, "until": None}
    decision = can_send(identity, MessageSource.AGENT.value, OutboundMessage())
    until = identity.window_expires_at
    return {
        "allowed": isinstance(decision, Allowed),
        "code": decision.code,
        "until": until.isoformat() if until and decision.code == "in_window" else None,
    }


def thread(conversation: Conversation, *, limit: int) -> dict[str, Any]:
    workspace = conversation.workspace
    page, more = selectors.thread_messages(workspace, conversation, limit=limit)
    names = selectors.flow_names_for(workspace, page)
    running = selectors.live_execution_for(workspace, conversation.contact)
    caps = capabilities_for(conversation.channel_connection.platform)
    return {
        **row(conversation, page[-1] if page else None),
        **_pause(conversation),
        "messages": [message(entry, names.get(entry.pk, "")) for entry in page],
        "has_more": more,
        "reply": _reply(conversation),
        "accepts": [kind for kind in ("image", "audio", "video", "file") if caps.supports_block(kind)],
        "max_text": min(caps.max_text_len or MAX_TEXT, MAX_TEXT),
        "running": running.flow.name if running else None,
        "scheduled": [
            {
                "id": str(reply.pk),
                "text": rendering.preview_of_body(reply.body),
                "send_at": reply.send_at.isoformat(),
                "status": reply.status,
                "error": (reply.error or "").split(":", 1)[0],
            }
            for reply in (
                *selectors.failed_replies_for(workspace, conversation),
                *selectors.pending_replies_for(workspace, conversation),
            )
        ],
    }


def compose(conversation: Conversation, text: str, files: list[Any], *, note: bool = False) -> OutboundMessage:
    """The message as Brightbean stores it. Refused whole, never sent without a part of it."""
    text = clean(text)
    if not note:
        require_writable(conversation.channel_connection)
    if note and files:
        raise ApiError("A note carries no files.", code="invalid_request", status=422)
    if not text and not files:
        raise ApiError("Write something first.", code="empty", status=422)
    caps = capabilities_for(conversation.channel_connection.platform)
    if not note and caps.max_text_len and len(text) > caps.max_text_len:
        raise ApiError("The text is too long for this channel.", code="too_long", status=422)
    blocks: list[Any] = [TextBlock(text=text)] if text else []
    for file in files:
        if not caps.supports_block(file.kind):
            raise ApiError("This channel cannot carry this file.", code="file_not_supported", status=422)
        if not (file.url.startswith("https://") and is_renderable_url(file.url)):
            raise ApiError("The address of a file must start with https://.", code="invalid_request", status=422)
        blocks.append(MediaBlock(kind=file.kind, url=file.url))
    return OutboundMessage(blocks=tuple(blocks))


def refused(entry: Message) -> bool:
    return entry.status == MessageStatus.FAILED
