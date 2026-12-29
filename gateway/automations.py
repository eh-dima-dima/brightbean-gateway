"""Saving and switching on an automation the panel built.

The panel sends the whole automation in one call. Either all of it is stored or
none of it: a graph that went live with yesterday's triggers is worse than an
error message.
"""

from typing import Any

from apps.api.errors import ApiError
from apps.channels.models import ChannelConnection
from apps.contacts import conditions
from apps.flows import services
from apps.flows.models import ExecutionStatus, Flow, FlowExecution, FlowStatus, StartedBy, Trigger, TriggerType
from apps.flows.schema import empty_graph
from apps.flows.triggers import services as triggers
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404

from gateway.models import ManagedAutomation
from gateway.workspaces import lock_workspace

__all__ = ["adopt", "detail", "get", "save", "set_posts", "summary"]


def get(workspace: Any, key: str) -> Flow:
    row = ManagedAutomation.objects.for_workspace(workspace).select_related("flow").filter(key=key).first()
    if row is None:
        raise Http404("No such automation.")
    return row.flow


def adopt(flow: Flow, key: str) -> None:
    ManagedAutomation.objects.create(workspace=flow.workspace, key=key, flow=flow)


def runs(workspace: Any) -> dict[Any, dict[str, int]]:
    """How often each automation ran and how often it reached its end. Tests do not count."""
    rows = (
        FlowExecution.objects.for_workspace(workspace)
        .exclude(started_by__startswith=StartedBy.PREVIEW)
        .order_by()
        .values("flow_id")
        .annotate(runs=Count("pk"), completed=Count("pk", filter=Q(status=ExecutionStatus.COMPLETED)))
    )
    return {row["flow_id"]: {"runs": row["runs"], "completed": row["completed"]} for row in rows}


def summary(key: str, flow: Flow) -> dict[str, Any]:
    return {
        "key": key,
        "flow_id": str(flow.pk),
        "name": flow.name,
        "folder": flow.folder,
        "status": flow.status,
        "updated_at": flow.updated_at.isoformat(),
        "triggers": triggers.summaries(flow),
    }


def detail(key: str, flow: Flow) -> dict[str, Any]:
    latest = services.latest_version(flow)
    live = services.published_version(flow)
    graph = latest.graph_json if latest else empty_graph()
    configs = {str(row.pk): row.config_json for row in triggers.triggers_for(flow)}
    body = summary(key, flow)
    for row in body["triggers"]:
        row["config"] = configs[row["id"]]
    return {
        **body,
        "graph": graph,
        "live_graph": live.graph_json if live else None,
        "validation": services.validate_for_workspace(graph, flow.workspace, flow=flow).as_dict(),
    }


def save(
    workspace: Any,
    key: str,
    *,
    name: str,
    folder: str,
    graph: dict[str, Any],
    trigger_rows: list[Any],
    activate: bool,
    user: Any,
) -> tuple[Flow, bool]:
    """Create or update the automation ``key``. ``(flow, triggers_applied)``.

    Triggers have no draft of their own: a change to one works at once. So a live
    automation saved without ``activate`` keeps its triggers, and the caller is
    told so.
    """
    # An error raised inside rolls everything back, the new flow included.
    with transaction.atomic():
        # Serialises two first saves of one key.
        lock_workspace(workspace)
        row = ManagedAutomation.objects.for_workspace(workspace).select_related("flow").filter(key=key).first()
        if row is None:
            flow = services.create_flow(workspace=workspace, name=name, folder=folder, user=user)
            adopt(flow, key)
        else:
            flow = row.flow
            if flow.status == FlowStatus.ARCHIVED:
                raise ApiError("Restore this automation first.", code="archived", status=409)
            services.rename_flow(flow, name)
            services.set_folder(flow, folder)

        checked = services.validate_for_workspace(graph, workspace, flow=flow)
        if checked.blocks_save:
            raise _invalid(checked.as_dict())
        services.save_draft(flow, graph, user=user)

        apply_triggers = activate or flow.status != FlowStatus.ACTIVE
        wanted: dict[Any, bool] = {}
        if apply_triggers:
            wanted = _replace_triggers(flow, trigger_rows)
        if activate:
            try:
                services.publish(flow, user=user)
            except services.FlowValidationError as exc:
                raise _invalid(exc.result.as_dict()) from exc
            except services.FlowPlanLimitError as exc:
                raise ApiError(str(exc), code="plan_limit", status=409) from exc
            # publish() switches on every trigger when all of them are off.
            for pk, enabled in wanted.items():
                Trigger.objects.for_workspace(workspace).filter(pk=pk).update(enabled=enabled)
    flow.refresh_from_db()
    return flow, apply_triggers


def set_posts(workspace: Any, key: str, post_ids: list[str]) -> Flow:
    """Which posts the comment triggers listen to, at once and without the draft going live."""
    with transaction.atomic():
        lock_workspace(workspace)  # as a save does
        flow = get(workspace, key)
        rows = [row for row in triggers.triggers_for(flow) if row.type == TriggerType.COMMENT]
        if not rows:
            raise ApiError("This automation does not listen to comments.", code="no_comment_trigger", status=409)
        for row in rows:
            triggers.update_trigger(row, config={**row.config_json, "post_scope": "specific", "post_ids": post_ids})
    return flow


def _replace_triggers(flow: Flow, rows: list[Any]) -> dict[Any, bool]:
    """Make the flow's triggers exactly ``rows``, in order.

    A trigger that keeps its place and type is updated, not remade: its priority
    is workspace-wide, and remaking it would send it behind every other
    automation.
    """
    current = list(triggers.triggers_for(flow))
    result: dict[Any, bool] = {}
    refs: set[str] = set()
    for index, row in enumerate(rows):
        _check_like_the_pages(flow, row, refs, index)
        connection = _connection(flow, row.connection_id)
        old = current[index] if index < len(current) else None
        try:
            if old is not None and old.type == row.type:
                trigger = triggers.update_trigger(old, config=row.config, connection=connection, connection_given=True)
                triggers.set_enabled(trigger, row.enabled)
            else:
                if old is not None:
                    triggers.delete_trigger(old)
                trigger = triggers.create_trigger(
                    flow, trigger_type=row.type, config=row.config, connection=connection, enabled=row.enabled
                )
        except triggers.TriggerValidationError as exc:
            raise ApiError(
                "A trigger is not valid.",
                code="invalid_trigger",
                status=422,
                index=index,
                issues=[issue.as_dict() for issue in exc.issues],
            ) from exc
        result[trigger.pk] = row.enabled
    for old in current[len(rows) :]:
        triggers.delete_trigger(old)
    return result


def _check_like_the_pages(flow: Flow, row: Any, refs: set[str], index: int) -> None:
    """What ``views_triggers`` checks beyond the config's shape.

    Without it a rule naming a deleted tag goes live and never fires, and two
    automations share one link while only the first of them runs.
    """
    if row.type == TriggerType.RULE and row.config.get("filters"):
        conditions.validate(flow.workspace, row.config["filters"])
    if row.type != TriggerType.REF_URL:
        return
    ref = str(row.config.get("ref") or "").strip()
    # This flow's own rows are about to be replaced, so only other flows count.
    others = Trigger.objects.for_workspace(flow.workspace_id).filter(type=TriggerType.REF_URL, config_json__ref=ref)
    holder = others.exclude(flow=flow).select_related("flow").first()
    if ref in refs or holder is not None:
        name = holder.flow.name if holder else flow.name
        raise ApiError(f"“{name}” already uses this link.", code="duplicate_ref", status=422, index=index)
    refs.add(ref)


def _connection(flow: Flow, connection_id: Any) -> Any:
    if connection_id is None:
        return None
    row = ChannelConnection.objects.for_workspace(flow.workspace_id).filter(pk=connection_id).first()
    if row is None:
        raise ApiError("No such channel.", code="unknown_channel", status=422)
    return row


def _invalid(validation: dict[str, Any]) -> ApiError:
    return ApiError("The automation is not valid.", code="invalid_automation", status=422, validation=validation)
