"""Automations: save, switch on, test, import."""

from typing import Annotated, Any
from uuid import UUID

from apps.api.errors import ApiError
from apps.api.schemas import StrictSchema
from apps.broadcasts.services import BROADCAST_FOLDER
from apps.channels import preview, views_preview
from apps.flows import analytics, services
from apps.flows.models import Flow, FlowStatus
from apps.flows.picklists import picklists
from apps.flows.portability import export, imports, library
from apps.flows.schema import json_schema, limits
from apps.flows.triggers.platforms import declared_platforms_for_flow
from apps.flows.triggers.schema import trigger_json_schema
from django.db import transaction
from django.http import Http404
from ninja import Field, Router, Status

from gateway import automations
from gateway.content import clean_json
from gateway.models import ManagedAutomation
from gateway.sequences import STEP_FOLDER
from gateway.templates import rework
from gateway.templates_de import NAMES
from gateway.workspaces import bind, lock_workspace

router = Router(tags=["automations"])


class TriggerIn(StrictSchema):
    type: str
    config: dict[str, Any] = {}
    connection_id: UUID | None = None
    enabled: bool = True


class AutomationIn(StrictSchema):
    name: str = Field(min_length=1, max_length=200)
    folder: str = Field("", max_length=200)
    graph: dict[str, Any]
    triggers: list[TriggerIn] = Field([], max_length=50)
    activate: bool = False


class PostsIn(StrictSchema):
    post_ids: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(max_length=50)


class ImportIn(StrictSchema):
    #: The caller names the automation; further flows of a bundle get ``<key>-2``, ``<key>-3``…
    key: str = Field(min_length=1, max_length=48)
    document: dict[str, Any]
    mapping: dict[str, dict[str, dict[str, Any]]] | None = None


@router.get("/schema", url_name="schema", response=dict)
def schema(request: Any) -> Any:
    """What a graph and a trigger may contain. The panel builds its editor from this."""
    return {"graph": json_schema(), "triggers": trigger_json_schema(), "limits": limits()}


@router.get("/templates", url_name="templates", response=dict)
def templates(request: Any) -> Any:
    return {
        "data": [
            {
                "slug": card.slug,
                "name": NAMES.get(card.name, card.name),
                "summary": card.summary,
                "category": card.category,
                "platforms": list(card.platforms),
                "needs": list(card.needs),
                "triggers": list(card.trigger_types),
                "steps": card.step_count,
                "calls_out": card.calls_out,
            }
            for card in library.template_cards()
        ]
    }


@router.get("/templates/{slug}", url_name="template", response=dict)
def template(request: Any, slug: str) -> Any:
    path = library.template_for_slug(slug)
    document = library.read_template(path)[0] if path is not None else None
    if document is None:
        raise Http404("No such template.")
    return rework(document)


@router.get("/projects/{project}/picklists", url_name="picklists", response=dict)
def project_picklists(request: Any, project: str) -> Any:
    workspace = bind(request, project)
    found = picklists(workspace)
    # The messages of broadcasts and series are automations too, but not ones to choose.
    hidden = {
        str(pk)
        for pk in Flow.objects.for_workspace(workspace)
        .filter(folder__in=(BROADCAST_FOLDER, STEP_FOLDER), managed__isnull=True)
        .values_list("pk", flat=True)
    }
    return {**found, "flows": [row for row in found["flows"] if row["id"] not in hidden]}


@router.get("/projects/{project}/automations", url_name="automations", response=dict)
def list_automations(request: Any, project: str) -> Any:
    workspace = bind(request, project)
    rows = (
        ManagedAutomation.objects.for_workspace(workspace)
        .select_related("flow__workspace")
        .order_by("flow__name", "pk")
    )
    counts = automations.runs(workspace)
    none = {"runs": 0, "completed": 0}
    return {"data": [{**automations.summary(row.key, row.flow), **counts.get(row.flow_id, none)} for row in rows]}


@router.post("/projects/{project}/automations/import", url_name="automation_import", response={200: dict, 201: dict})
def import_automation(request: Any, project: str, payload: ImportIn) -> Any:
    """Without ``mapping``: the questions the file raises. With it: the import."""
    workspace = bind(request, project)
    document, issues = imports.parse_and_validate(_dump(payload.document))
    if document is None or issues:
        raise ApiError(
            "This file is not a valid automation.",
            code="invalid_document",
            status=422,
            issues=[issue.as_dict() for issue in issues],
        )
    mapping = payload.mapping or imports.default_mapping(workspace, document, user=request.user)
    plan = imports.plan_import(workspace, document, mapping)
    if payload.mapping is None or not plan.can_apply:
        return Status(200, _plan(plan, mapping))
    keys = [payload.key if index == 0 else f"{payload.key}-{index + 1}" for index in range(len(document["flows"]))]
    try:
        with transaction.atomic():
            # The same lock as a save, so a repeated import cannot land twice.
            lock_workspace(workspace)
            if ManagedAutomation.objects.for_workspace(workspace).filter(key__in=keys).exists():
                raise ApiError("This key is taken.", code="key_taken", status=409)
            flows = imports.apply_import(workspace, document, mapping, user=request.user)
            for key, flow in zip(keys, flows, strict=True):
                automations.adopt(flow, key)
    except imports.ImportRefusedError as exc:
        raise ApiError(str(exc), code="invalid_document", status=422) from exc
    return Status(201, {"data": [automations.detail(key, flow) for key, flow in zip(keys, flows, strict=True)]})


def _dump(document: dict[str, Any]) -> bytes:
    import json

    return json.dumps(document).encode("utf-8")


def _plan(plan: Any, mapping: dict[str, Any]) -> dict[str, Any]:
    return {
        "can_apply": plan.can_apply,
        "mapping": mapping,
        "questions": [
            {
                "kind": row.requirement.kind,
                "key": row.requirement.key,
                "name": row.requirement.name,
                "used_by": row.requirement.used_by,
                "optional": row.requirement.optional,
                "problem": row.problem,
            }
            for row in plan.resolutions
        ],
        "outbound_requests": plan.outbound_requests,
        "notes": plan.notes,
        "flows": plan.flow_names,
    }


@router.get("/projects/{project}/automations/{key}", url_name="automation", response=dict)
def get_automation(request: Any, project: str, key: str) -> Any:
    return automations.detail(key, automations.get(bind(request, project), key))


@router.put("/projects/{project}/automations/{key}", url_name="automation_put", response=dict)
def put_automation(request: Any, project: str, key: str, payload: AutomationIn) -> Any:
    if len(key) > 64:
        raise ApiError("The automation key is too long.", code="invalid_request", status=422)
    workspace = bind(request, project)
    flow, applied = automations.save(
        workspace,
        key,
        name=payload.name,
        folder=payload.folder,
        graph=payload.graph,
        trigger_rows=payload.triggers,
        activate=payload.activate,
        user=request.user,
    )
    return {**automations.detail(key, flow), "triggers_applied": applied}


@router.put("/projects/{project}/automations/{key}/posts", url_name="automation_posts", response=dict)
def set_posts(request: Any, project: str, key: str, payload: PostsIn) -> Any:
    """Only these posts from now on. An empty list is no post at all, never every post."""
    if len(set(payload.post_ids)) != len(payload.post_ids):
        raise ApiError("A post is named twice.", code="invalid_request", status=422)
    clean_json(payload.post_ids)
    flow = automations.set_posts(bind(request, project), key, payload.post_ids)
    return {"post_ids": payload.post_ids, "live": flow.status == FlowStatus.ACTIVE}


@router.post("/projects/{project}/automations/{key}/offline", url_name="automation_offline", response=dict)
def take_offline(request: Any, project: str, key: str) -> Any:
    flow = automations.get(bind(request, project), key)
    try:
        stopped = services.take_offline(flow)
    except services.FlowNotLiveError as exc:
        raise ApiError(str(exc), code="not_live", status=409) from exc
    flow.refresh_from_db()
    return {**automations.summary(key, flow), "stopped": stopped}


@router.post("/projects/{project}/automations/{key}/archive", url_name="automation_archive", response=dict)
def archive(request: Any, project: str, key: str) -> Any:
    """Off first, so the conversations inside stop instead of running unseen."""
    flow = automations.get(bind(request, project), key)
    if flow.status == FlowStatus.ACTIVE:
        services.take_offline(flow)
        flow.refresh_from_db()
    return automations.summary(key, services.archive_flow(flow))


@router.post("/projects/{project}/automations/{key}/restore", url_name="automation_restore", response=dict)
def restore(request: Any, project: str, key: str) -> Any:
    """Out of the archive. Anything else is already where the caller wants it."""
    flow = automations.get(bind(request, project), key)
    if flow.status == FlowStatus.ARCHIVED:
        try:
            services.restore_flow(flow)
        except services.FlowPlanLimitError as exc:
            raise ApiError(str(exc), code="plan_limit", status=409) from exc
    return automations.summary(key, flow)


@router.get("/projects/{project}/automations/{key}/export", url_name="automation_export", response=dict)
def export_automation(request: Any, project: str, key: str) -> Any:
    return export.export_document(automations.get(bind(request, project), key), bundle=True)


@router.get("/projects/{project}/automations/{key}/stats", url_name="automation_stats", response=dict)
def stats(request: Any, project: str, key: str, days: int | None = None) -> Any:
    workspace = bind(request, project)
    flow = automations.get(workspace, key)
    found = analytics.stats(workspace, flow.pk, days=days)
    return {"available": found is not None, **(found or {})}


@router.post("/projects/{project}/automations/{key}/test-link", url_name="automation_test", response=dict)
def test_link(request: Any, project: str, key: str, platform: str = "") -> Any:
    """A link that runs the saved draft in a real chat with the person who opens it."""
    flow = automations.get(bind(request, project), key)
    wanted = (platform,) if platform else declared_platforms_for_flow(flow)
    for platform in views_preview._testable(wanted):
        connection, handle, _ = views_preview._connection_for(request, platform)
        if connection is None:
            continue
        _, token = preview.mint(flow=flow, connection=connection, user=request.user)
        return {
            "platform": platform,
            "url": preview.preview_link(connection, handle, preview.start_payload(token)),
            "send_a_message": platform in preview.PREVIEW_INSTRUCTIONS,
            "expires_in": int(preview.PREVIEW_LINK_TTL.total_seconds()),
        }
    raise ApiError("No connected channel can run this test.", code="no_test_channel", status=409)
