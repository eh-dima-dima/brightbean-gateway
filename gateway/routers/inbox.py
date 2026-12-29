"""Conversations: read, answer, take over from the automation."""

from dataclasses import replace
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from apps.api.errors import ApiError
from apps.api.schemas import StrictSchema
from apps.common.shortcuts import get_scoped_object_or_404
from apps.contacts.models import ContactStatus
from apps.flows.engine import stop_automation
from apps.inbox import selectors, services
from apps.inbox import views as inbox_views
from apps.inbox.models import DeferredStatus, ScheduledReply
from apps.messaging import services as messaging
from apps.messaging.models import Conversation, ConversationState, Message, MessageDirection, MessageSource
from apps.messaging.rendering import outbound_from_body
from django.db import transaction
from django.db.models import Count
from django.http import Http404
from django.utils import timezone
from ninja import Field, Query, Router, Status

from gateway import conversations, team
from gateway.content import check_time
from gateway.workspaces import bind

router = Router(tags=["inbox"])


class FileIn(StrictSchema):
    kind: Literal["image", "audio", "video", "file"]
    url: str = Field(max_length=2000)


class MessageIn(StrictSchema):
    #: Made by the caller per composed message: a repeated call sends nothing twice.
    token: UUID
    text: str = Field("", max_length=conversations.MAX_TEXT)
    files: list[FileIn] = Field([], max_length=10)
    note: bool = False


class LaterIn(StrictSchema):
    token: UUID
    text: str = Field("", max_length=conversations.MAX_TEXT)
    files: list[FileIn] = Field([], max_length=10)
    send_at: datetime


class RetryIn(StrictSchema):
    token: UUID


class StateIn(StrictSchema):
    state: Literal["open", "done"]


class PauseIn(StrictSchema):
    paused: bool


def _conversation(request: Any, project: str, pk: UUID) -> Conversation:
    # Without the status a person whose erasure still runs would stay readable.
    return get_scoped_object_or_404(Conversation, bind(request, project), pk=pk, contact__status=ContactStatus.ACTIVE)


@router.get("/projects/{project}/conversations", url_name="conversations", response=dict)
def list_conversations(
    request: Any,
    project: str,
    label: Annotated[list[UUID], Query(default_factory=list)],
    state: Literal["open", "done"] = "open",
    channel: UUID | None = None,
    assignee: str = "",
    q: str = "",
    offset: int = Query(0, ge=0, le=100_000),
) -> Any:
    """Newest first. ``unread`` is shared by the project: the panel is one reader."""
    workspace = bind(request, project)
    who = ""
    if assignee == team.UNASSIGNED:
        who = selectors.ASSIGNEE_UNASSIGNED
    elif assignee:
        who = str(team.person_named(workspace, assignee).user_id)
    found = selectors.conversations_for(
        workspace,
        viewer=request.user,
        state=state,
        connection_id=channel or "",
        assignee=who,
        label=label or "",
        search=conversations.clean(q),
    )
    found = found.filter(contact__status=ContactStatus.ACTIVE)
    page = list(found[offset : offset + selectors.PAGE_SIZE + 1])
    more = len(page) > selectors.PAGE_SIZE
    page = page[: selectors.PAGE_SIZE]
    last = selectors.last_messages_by_conversation(workspace, page)
    marks = team.marks(workspace, page)
    totals = dict(
        Conversation.objects.for_workspace(workspace)
        .filter(contact__status=ContactStatus.ACTIVE)
        .order_by()
        .values_list("state")
        .annotate(total=Count("pk"))
    )
    return {
        "data": [{**conversations.row(entry, last.get(entry.pk)), **marks[entry.pk]} for entry in page],
        "next_offset": offset + selectors.PAGE_SIZE if more else None,
        "open": totals.get(ConversationState.OPEN, 0),
        "done": totals.get(ConversationState.DONE, 0),
        "unread": selectors.unread_count_for(workspace, request.user),
    }


@router.get("/projects/{project}/conversations/{uuid:conversation}", url_name="conversation", response=dict)
def get_conversation(
    request: Any,
    project: str,
    conversation: UUID,
    limit: int = Query(selectors.PAGE_SIZE, ge=1, le=selectors.MAX_THREAD_MESSAGES),
) -> Any:
    """The newest ``limit`` messages, oldest first. Reading marks nothing as read."""
    row = _conversation(request, project, conversation)
    people = team.people_by_user(row.workspace)
    return {
        **conversations.thread(row, limit=limit),
        **team.marks(row.workspace, [row])[row.pk],
        "reminders": [
            team.reminder_out(entry, people) for entry in team.reminders_for(row.workspace, conversation=row)
        ],
    }


@router.post(
    "/projects/{project}/conversations/{uuid:conversation}/read", url_name="conversation_read", response={204: None}
)
def mark_read(request: Any, project: str, conversation: UUID) -> Any:
    services.mark_read(_conversation(request, project, conversation), request.user, at=timezone.now())
    return Status(204, None)


@router.post(
    "/projects/{project}/conversations/{uuid:conversation}/messages",
    url_name="conversation_send",
    response={201: dict},
)
def send(request: Any, project: str, conversation: UUID, payload: MessageIn) -> Any:
    """An answer or a note. A refused answer is a message with ``status: failed``, not an error."""
    row = _conversation(request, project, conversation)
    outbound = conversations.compose(row, payload.text, payload.files, note=payload.note)
    message = messaging.send_as_agent(
        workspace=row.workspace,
        contact=row.contact,
        connection=row.channel_connection,
        outbound=outbound,
        idempotency_key=f"inbox:{'note' if payload.note else 'reply'}:{payload.token.hex}",
        internal=payload.note,
    )
    return Status(201, conversations.message(message))


@router.post(
    "/projects/{project}/conversations/{uuid:conversation}/messages/{uuid:message}/retry",
    url_name="conversation_retry",
    response={201: dict},
)
def retry(request: Any, project: str, conversation: UUID, message: UUID, payload: RetryIn) -> Any:
    """Only a person's own failed answer: Brightbean's rule, for the reason given in ``inbox.views.retry``."""
    row = _conversation(request, project, conversation)
    original = get_scoped_object_or_404(Message, row.workspace, pk=message, conversation=row)
    if (
        not conversations.refused(original)
        or original.internal
        or original.direction != MessageDirection.OUT
        or original.source != MessageSource.AGENT
    ):
        raise ApiError("This message cannot be sent again.", code="not_retryable", status=409)
    conversations.require_writable(row.channel_connection)
    again = messaging.send_as_agent(
        workspace=row.workspace,
        contact=row.contact,
        connection=row.channel_connection,
        # Without the tag of the first try, so it is decided on what is true now.
        outbound=replace(outbound_from_body(original.body), tag=None, template_ref=None),
        idempotency_key=f"inbox:retry:{original.pk}:{payload.token.hex}",
    )
    return Status(201, conversations.message(again))


@router.get(
    "/projects/{project}/conversations/{uuid:conversation}/messages/{uuid:message}/media/{int:index}",
    url_name="conversation_media",
)
def media(request: Any, project: str, conversation: UUID, message: UUID, index: int) -> Any:
    """A file only Brightbean's channel may fetch. It decides the type and what may open in the page."""
    workspace = bind(request, project)
    view = inbox_views.media
    while hasattr(view, "__wrapped__"):  # past the sign-in and role checks of Brightbean's pages
        view = view.__wrapped__
    return view(request, str(workspace.pk), str(conversation), str(message), index)


@router.post(
    "/projects/{project}/conversations/{uuid:conversation}/state", url_name="conversation_state", response=dict
)
def set_state(request: Any, project: str, conversation: UUID, payload: StateIn) -> Any:
    row = _conversation(request, project, conversation)
    if payload.state == ConversationState.DONE:
        messaging.close_conversation(row)
    else:
        messaging.open_conversation(workspace=row.workspace, contact=row.contact, connection=row.channel_connection)
    row.refresh_from_db(fields=["state"])
    return {"state": row.state}


@router.post(
    "/projects/{project}/conversations/{uuid:conversation}/automation",
    url_name="conversation_automation",
    response=dict,
)
def pause(request: Any, project: str, conversation: UUID, payload: PauseIn) -> Any:
    """``paused: true`` ends the running automation and ignores messages of this conversation until ``paused: false``.

    Brightbean asks about the pause only when a message comes in. A rule, a series or a
    broadcast still reaches the person.
    """
    row = _conversation(request, project, conversation)
    messaging.pause_automation(row, conversations.FOREVER if payload.paused else None)
    stopped = stop_automation(row.contact) if payload.paused else 0
    return {"paused": payload.paused, "stopped": stopped}


@router.post(
    "/projects/{project}/conversations/{uuid:conversation}/scheduled",
    url_name="conversation_schedule",
    response={201: dict},
)
def schedule(request: Any, project: str, conversation: UUID, payload: LaterIn) -> Any:
    """Whether it may go out is decided when it is due. A refusal stays in ``scheduled`` as ``failed``."""
    row = _conversation(request, project, conversation)
    check_time(payload.send_at)
    # Together: a reply stored without its place in the queue would never go out.
    with transaction.atomic():
        reply = services.schedule_reply(
            row,
            body=conversations.compose(row, payload.text, payload.files).to_body(),
            send_at=payload.send_at,
            created_by=request.user,
            compose_token=payload.token.hex,
        )
    if reply.status not in {DeferredStatus.PENDING, DeferredStatus.SENT}:
        raise ApiError("This answer was already cancelled.", code="cancelled", status=409)
    return Status(201, {"id": str(reply.pk), "send_at": reply.send_at.isoformat()})


@router.delete(
    "/projects/{project}/conversations/{uuid:conversation}/scheduled/{uuid:reply}",
    url_name="conversation_unschedule",
    response={204: None},
)
def unschedule(request: Any, project: str, conversation: UUID, reply: UUID) -> Any:
    """Cancels a waiting answer, or puts away the notice of one that failed."""
    row = _conversation(request, project, conversation)
    found = get_scoped_object_or_404(ScheduledReply, row.workspace, pk=reply, conversation=row)
    if not services.cancel_scheduled_reply(found):
        raise Http404("This answer is no longer waiting.")
    return Status(204, None)
