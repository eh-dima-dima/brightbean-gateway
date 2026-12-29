"""WhatsApp templates: written here, reviewed by Meta."""

from typing import Any, Literal
from uuid import UUID

from apps.api.errors import ApiError
from apps.api.schemas import StrictSchema
from apps.broadcasts.models import LIVE_STATUSES, Broadcast
from apps.channels import whatsapp_templates
from apps.channels.forms_whatsapp import QUICK_REPLY_SLOTS, WhatsAppTemplateForm
from apps.channels.models import ChannelConnection, WhatsAppTemplate, WhatsAppTemplateStatus
from apps.channels.providers.exceptions import APIError
from apps.common.platforms import Platform
from apps.common.shortcuts import get_scoped_object_or_404
from apps.flows.models import FlowStatus, FlowVersion
from django.db import IntegrityError, transaction
from django.http import Http404
from ninja import Field, Query, Router, Status

from gateway.broadcasts import channel_out
from gateway.conversations import require_writable
from gateway.workspaces import bind

router = Router(tags=["whatsapp"])

PAGE = 50
EDITABLE = {WhatsAppTemplateStatus.DRAFT, WhatsAppTemplateStatus.REJECTED}


class UrlButtonIn(StrictSchema):
    text: str = Field(min_length=1)
    url: str = Field(min_length=1, max_length=2000)


class TemplateIn(StrictSchema):
    """The lengths are checked by Brightbean's own form."""

    channel: UUID
    name: str
    language: str
    category: Literal["marketing", "utility", "authentication"]
    header: str = ""
    body: str
    footer: str = ""
    quick_replies: list[str] = Field([], max_length=QUICK_REPLY_SLOTS)
    url_button: UrlButtonIn | None = None


def _out(row: WhatsAppTemplate) -> dict[str, Any]:
    parts = row.body_structure if isinstance(row.body_structure, dict) else {}
    buttons = whatsapp_templates.effective_buttons(parts)
    links = [{"text": item["text"], "url": item["url"]} for item in buttons if item.get("type") == "url"]
    return {
        "id": str(row.pk),
        "channel": channel_out(row.channel_connection),
        "name": row.name,
        "language": row.language,
        "category": row.category,
        "status": row.status,
        "rejected_reason": row.rejected_reason,
        **{part: (parts.get(part) or {}).get("text", "") for part in ("header", "body", "footer")},
        "quick_replies": [item["text"] for item in buttons if item.get("type") != "url"],
        "url_button": links[0] if links else None,
        "slots": list(whatsapp_templates.slots_for(row)),
        "updated_at": row.updated_at.isoformat(),
    }


def _locked(workspace: Any, pk: UUID) -> WhatsAppTemplate:
    """Held while Meta is asked too, so an edit cannot part our text from the one under review."""
    row = (
        WhatsAppTemplate.objects.for_workspace(workspace)
        .select_related("channel_connection", "workspace")
        .select_for_update(of=("self",))
        .filter(pk=pk)
        .first()
    )
    if row is None:
        raise Http404("No such template.")
    return row


def _save(workspace: Any, payload: TemplateIn, row: WhatsAppTemplate | None) -> WhatsAppTemplate:
    channel = get_scoped_object_or_404(
        ChannelConnection, workspace, pk=payload.channel, platform=Platform.WHATSAPP.value
    )
    require_writable(channel)
    button = payload.url_button
    form = WhatsAppTemplateForm(
        {
            "channel_connection": str(channel.pk),
            "name": payload.name,
            "language": payload.language,
            "category": payload.category,
            "header_text": payload.header,
            "body_text": payload.body,
            "footer_text": payload.footer,
            "url_button_text": button.text if button else "",
            "url_button_url": button.url if button else "",
            **{f"quick_reply_{index}": text for index, text in enumerate(payload.quick_replies)},
        },
        instance=row,
        workspace=workspace,
    )
    taken = ApiError("This number already has a template with this name and language.", code="name_taken", status=409)
    if form.has_error("__all__", "unique_together"):
        raise taken
    if not form.is_valid():
        raise ApiError(
            "The template is not valid.", code="invalid_template", status=422, fields=form.errors.get_json_data()
        )
    saved = form.save(commit=False)
    saved.workspace = workspace
    saved.body_structure = form.body_structure()
    whatsapp_templates.reset_to_draft(saved)
    try:
        with transaction.atomic():
            saved.save()
    except IntegrityError as exc:
        raise taken from exc
    return saved


@router.get("/projects/{project}/whatsapp-templates", url_name="whatsapp_templates", response=dict)
def list_templates(
    request: Any,
    project: str,
    channel: UUID | None = None,
    status: Literal["draft", "pending", "approved", "rejected"] | None = None,
    offset: int = Query(0, ge=0, le=1_000_000),
) -> Any:
    rows = WhatsAppTemplate.objects.for_workspace(bind(request, project)).select_related("channel_connection")
    if channel is not None:
        rows = rows.filter(channel_connection_id=channel)
    if status is not None:
        rows = rows.filter(status=status)
    page = list(rows.order_by("name", "language", "pk")[offset : offset + PAGE + 1])
    return {"data": [_out(row) for row in page[:PAGE]], "next_offset": offset + PAGE if len(page) > PAGE else None}


@router.post("/projects/{project}/whatsapp-templates", url_name="whatsapp_template_create", response={201: dict})
def create(request: Any, project: str, payload: TemplateIn) -> Any:
    """A draft. Meta sees it after ``submit``."""
    return Status(201, _out(_save(bind(request, project), payload, None)))


@router.get("/projects/{project}/whatsapp-templates/{uuid:template}", url_name="whatsapp_template", response=dict)
def get_template(request: Any, project: str, template: UUID) -> Any:
    return _out(get_scoped_object_or_404(WhatsAppTemplate, bind(request, project), pk=template))


@router.put("/projects/{project}/whatsapp-templates/{uuid:template}", url_name="whatsapp_template_put", response=dict)
def update(request: Any, project: str, template: UUID, payload: TemplateIn) -> Any:
    """Turns it into a draft again."""
    workspace = bind(request, project)
    with transaction.atomic():
        row = _locked(workspace, template)
        if row.status not in EDITABLE:
            raise ApiError("Meta has this template. Make a new one.", code="not_editable", status=409)
        return _out(_save(workspace, payload, row))


@router.post(
    "/projects/{project}/whatsapp-templates/{uuid:template}/submit", url_name="whatsapp_template_submit", response=dict
)
def submit(request: Any, project: str, template: UUID) -> Any:
    """Hands it to Meta. One that is there already is answered as it is."""
    with transaction.atomic():
        row = _locked(bind(request, project), template)
        if row.status in EDITABLE:
            require_writable(row.channel_connection)
            try:
                whatsapp_templates.submit(row)
            except APIError as exc:
                raise ApiError(f"Meta did not take the template: {exc}", code="meta_refused", status=502) from exc
        return _out(row)


@router.post(
    "/projects/{project}/whatsapp-templates/{uuid:template}/refresh",
    url_name="whatsapp_template_refresh",
    response=dict,
)
def refresh(request: Any, project: str, template: UUID) -> Any:
    with transaction.atomic():
        row = _locked(bind(request, project), template)
        if not row.meta_template_id:
            raise ApiError("Meta does not have this template yet.", code="not_submitted", status=409)
        try:
            whatsapp_templates.refresh_status(row)
        except APIError as exc:
            raise ApiError("Meta did not answer about this template.", code="meta_refused", status=502) from exc
        return _out(row)


def _used(row: WhatsAppTemplate) -> bool:
    """A broadcast on its way, or a live automation or series step."""
    step = {"nodes": [{"config": {"whatsapp_template": {"template_id": str(row.pk)}}}]}
    return (
        Broadcast.objects.for_workspace(row.workspace_id)
        .filter(whatsapp_template=row, status__in=LIVE_STATUSES)
        .exists()
        or FlowVersion.objects.for_workspace(row.workspace_id)
        .filter(published=True, flow__status=FlowStatus.ACTIVE, graph_json__contains=step)
        .exists()
    )


@router.delete(
    "/projects/{project}/whatsapp-templates/{uuid:template}", url_name="whatsapp_template_delete", response={204: None}
)
def delete(request: Any, project: str, template: UUID) -> Any:
    """At Meta and here. When Meta refuses, it is still gone here: Brightbean's rule."""
    with transaction.atomic():
        row = _locked(bind(request, project), template)
        if _used(row):
            raise ApiError("Something that is live still sends this template.", code="in_use", status=409)
        whatsapp_templates.delete_template(row)
    return Status(204, None)
