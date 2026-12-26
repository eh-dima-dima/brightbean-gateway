"""Projects and their channels."""

from typing import Any
from uuid import UUID

from apps.api.errors import ApiError
from apps.api.schemas import StrictSchema
from apps.channels import views as channel_views
from apps.channels.capabilities import capabilities_for
from apps.channels.models import ChannelConnection, ConnectionStatus
from apps.channels.plan import plan_locked, plan_refusal
from apps.channels.providers.exceptions import APIError
from apps.common.platforms import Platform
from apps.common.shortcuts import get_scoped_object_or_404
from apps.common.windows import is_valid_timezone
from django.http import Http404
from ninja import Field, Router, Status

from gateway import connect
from gateway.models import DeadChannel
from gateway.workspaces import archive_workspace, bind, disable_channel, ensure_workspace

router = Router(tags=["projects"])


class ProjectIn(StrictSchema):
    name: str = Field(min_length=1, max_length=200)
    timezone: str = Field("", max_length=63)


class CredentialsIn(StrictSchema):
    fields: dict[str, str]


class StartIn(StrictSchema):
    return_url: str


class TicketIn(StrictSchema):
    ticket: str


class FinishIn(StrictSchema):
    ticket: str
    account_id: str


class ChannelIn(StrictSchema):
    enabled: bool


@router.put("/projects/{project}", url_name="project_put", response={200: dict, 201: dict})
def put_project(request: Any, project: str, payload: ProjectIn) -> Any:
    if not project.replace("-", "").replace("_", "").isalnum() or len(project) > 64:
        raise ApiError("The project key is not valid.", code="invalid_request", status=422)
    if payload.timezone and not is_valid_timezone(payload.timezone):
        raise ApiError("The time zone is not valid.", code="invalid_request", status=422)
    workspace, created = ensure_workspace(project, name=payload.name, timezone=payload.timezone)
    return Status(201 if created else 200, {"key": project, "workspace_id": str(workspace.pk)})


@router.delete("/projects/{project}", url_name="project_archive", response={204: None})
def archive_project(request: Any, project: str) -> Any:
    """Archive, never delete: contacts and conversations stay, automations and channels stop."""
    archive_workspace(bind(request, project))
    return Status(204, None)


def channel_payload(request: Any, row: ChannelConnection, last_event_at: Any = None) -> dict[str, Any]:
    caps = capabilities_for(row.platform)
    pasted = row.platform in {Platform.SMS, Platform.EMAIL, Platform.WHATSAPP}
    return {
        "id": str(row.pk),
        "platform": row.platform,
        "name": row.display_name,
        "status": row.status,
        "external_id": row.external_id,
        "webhook_url": channel_views._webhook_url(request, row) if pasted else "",
        "last_event_at": last_event_at,
        "limits": {
            "text": caps.max_text_len,
            "buttons": caps.max_buttons,
            "quick_replies": caps.max_quick_replies,
            "window_hours": caps.window_hours,
            "blocks": [
                kind
                for kind in ("text", "image", "audio", "video", "file", "card", "gallery")
                if caps.supports_block(kind)
            ],
        },
    }


@router.get("/projects/{project}/channels", url_name="channels", response=dict)
def list_channels(request: Any, project: str) -> Any:
    workspace = bind(request, project)
    rows = list(ChannelConnection.objects.for_workspace(workspace).order_by("platform", "display_name"))
    seen = channel_views._last_events_for(rows)
    return {"data": [channel_payload(request, row, seen.get(row.pk)) for row in rows]}


@router.post("/projects/{project}/channels/{platform}/credentials", url_name="channel_paste", response={201: dict})
def paste_channel(request: Any, project: str, platform: str, payload: CredentialsIn) -> Any:
    bind(request, project)
    row, notes = connect.connect_pasted(request, platform, payload.fields)
    return Status(201, {"channel": channel_payload(request, row), "notes": notes})


@router.post("/projects/{project}/channels/{platform}/sign-in", url_name="channel_sign_in", response=dict)
def sign_in(request: Any, project: str, platform: str, payload: StartIn) -> Any:
    bind(request, project)
    return connect.start(request, platform, payload.return_url)


@router.post("/projects/{project}/sign-ins/{uuid:attempt}/accounts", url_name="sign_in_accounts", response=dict)
def sign_in_accounts(request: Any, project: str, attempt: UUID, payload: TicketIn) -> Any:
    bind(request, project)
    return {"data": connect.accounts(request, attempt, payload.ticket)}


@router.post("/projects/{project}/sign-ins/{uuid:attempt}/finish", url_name="sign_in_finish", response={201: dict})
def sign_in_finish(request: Any, project: str, attempt: UUID, payload: FinishIn) -> Any:
    bind(request, project)
    row, notes = connect.finish(request, attempt, payload.ticket, payload.account_id)
    return Status(201, {"channel": channel_payload(request, row), "notes": notes})


def _channel(request: Any, project: str, channel: UUID) -> ChannelConnection:
    return get_scoped_object_or_404(ChannelConnection, bind(request, project), pk=channel)


@router.patch("/projects/{project}/channels/{uuid:channel}", url_name="channel_update", response=dict)
def update_channel(request: Any, project: str, channel: UUID, payload: ChannelIn) -> Any:
    row = _channel(request, project, channel)
    if not payload.enabled:
        disable_channel(row)
    elif row.status == ConnectionStatus.NEEDS_REAUTH or DeadChannel.objects.filter(channel=row).exists():
        raise ApiError("Sign in again to use this channel.", code="needs_reauth", status=409)
    else:
        with plan_locked(row.workspace):
            refusal = plan_refusal(row.workspace) if row.status == ConnectionStatus.DISABLED else ""
            if refusal:
                raise ApiError(refusal, code="plan_limit", status=409)
            row.status = ConnectionStatus.ACTIVE
            row.save(update_fields=["status", "updated_at"])
    return channel_payload(request, row, channel_views._last_event_at(row))


@router.delete("/projects/{project}/channels/{uuid:channel}", url_name="channel_delete", response={204: None})
def delete_channel(request: Any, project: str, channel: UUID) -> Any:
    row = _channel(request, project, channel)
    channel_views._notify_disconnect(row)
    row.delete()
    return Status(204, None)


@router.get("/projects/{project}/channels/{uuid:channel}/posts", url_name="channel_posts", response=dict)
def channel_posts(request: Any, project: str, channel: UUID) -> Any:
    """Recent posts, for a comment trigger."""
    from apps.channels.providers import instagram, messenger

    row = _channel(request, project, channel)
    readers: dict[str, Any] = {
        Platform.INSTAGRAM.value: instagram.recent_media,
        Platform.MESSENGER.value: messenger.recent_posts,
    }
    if row.platform not in readers:
        raise Http404("This channel has no posts.")
    try:
        return {"data": readers[row.platform](row)}
    except APIError as exc:
        raise ApiError("Meta would not list the posts.", code="meta_refused", status=502) from exc
