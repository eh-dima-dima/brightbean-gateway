"""One message to many people."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from apps.api.schemas import StrictSchema
from apps.broadcasts.models import Broadcast
from apps.common.shortcuts import get_scoped_object_or_404
from ninja import Field, Query, Router, Status

from gateway import broadcasts
from gateway.conversations import clean
from gateway.workspaces import bind

router = Router(tags=["broadcasts"])

PAGE = 50


class PreviewIn(broadcasts.AudienceIn):
    channel: UUID
    message_tag: str = Field("", max_length=64)
    template: UUID | None = None


class SendIn(StrictSchema):
    #: Always said: ``null`` is now.
    send_at: datetime | None


class DuplicateIn(StrictSchema):
    name: str = Field("", max_length=200)


@router.get("/projects/{project}/broadcast-options", url_name="broadcast_options", response=dict)
def options(request: Any, project: str) -> Any:
    return {"data": broadcasts.options(bind(request, project))}


@router.post("/projects/{project}/broadcasts/audience", url_name="broadcast_audience", response=dict)
def audience(request: Any, project: str, payload: PreviewIn) -> Any:
    return broadcasts.preview(bind(request, project), payload)


@router.get("/projects/{project}/broadcasts", url_name="broadcasts", response=dict)
def list_broadcasts(
    request: Any,
    project: str,
    status: Annotated[list[Literal["draft", "scheduled", "sending", "sent", "cancelled"]], Query(default_factory=list)],
    channel: UUID | None = None,
    q: str = Query("", max_length=200),
    offset: int = Query(0, ge=0, le=1_000_000),
) -> Any:
    rows = Broadcast.objects.for_workspace(bind(request, project)).select_related("channel_connection")
    if clean(q):
        rows = rows.filter(name__icontains=clean(q))
    if status:
        rows = rows.filter(status__in=status)
    if channel is not None:
        rows = rows.filter(channel_connection_id=channel)
    page = list(rows.order_by("-created_at", "-pk")[offset : offset + PAGE + 1])
    return {
        "data": [broadcasts.summary(row) for row in page[:PAGE]],
        "next_offset": offset + PAGE if len(page) > PAGE else None,
    }


@router.post("/projects/{project}/broadcasts", url_name="broadcast_create", response={201: dict})
def create(request: Any, project: str, payload: broadcasts.BroadcastIn) -> Any:
    workspace = bind(request, project)
    return Status(201, broadcasts.detail(broadcasts.save(workspace, None, payload, user=request.user)))


@router.get("/projects/{project}/broadcasts/{uuid:broadcast}", url_name="broadcast", response=dict)
def get_broadcast(request: Any, project: str, broadcast: UUID) -> Any:
    return broadcasts.detail(get_scoped_object_or_404(Broadcast, bind(request, project), pk=broadcast))


@router.patch("/projects/{project}/broadcasts/{uuid:broadcast}", url_name="broadcast_update", response=dict)
def update(request: Any, project: str, broadcast: UUID, payload: broadcasts.BroadcastIn) -> Any:
    workspace = bind(request, project)
    return broadcasts.detail(broadcasts.save(workspace, broadcast, payload, user=request.user))


@router.delete("/projects/{project}/broadcasts/{uuid:broadcast}", url_name="broadcast_delete", response={204: None})
def delete(request: Any, project: str, broadcast: UUID) -> Any:
    broadcasts.delete(bind(request, project), broadcast)
    return Status(204, None)


@router.post(
    "/projects/{project}/broadcasts/{uuid:broadcast}/send",
    url_name="broadcast_send",
    response={200: dict, 202: dict},
)
def send(request: Any, project: str, broadcast: UUID, payload: SendIn) -> Any:
    """202: started or scheduled by this call. 200: it already was, nothing is sent again."""
    row, started = broadcasts.send(bind(request, project), broadcast, payload.send_at)
    return Status(202 if started else 200, broadcasts.detail(row))


@router.post("/projects/{project}/broadcasts/{uuid:broadcast}/cancel", url_name="broadcast_cancel", response=dict)
def cancel(request: Any, project: str, broadcast: UUID) -> Any:
    """What has gone out stays out."""
    return broadcasts.detail(broadcasts.cancel(bind(request, project), broadcast))


@router.post(
    "/projects/{project}/broadcasts/{uuid:broadcast}/duplicate", url_name="broadcast_duplicate", response={201: dict}
)
def duplicate(request: Any, project: str, broadcast: UUID, payload: DuplicateIn) -> Any:
    """A new draft without a time."""
    workspace = bind(request, project)
    row = broadcasts.duplicate(workspace, broadcast, clean(payload.name), user=request.user)
    return Status(201, broadcasts.detail(row))
