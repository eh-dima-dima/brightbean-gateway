"""Series of messages for the panel.

A step of Brightbean starts an automation. The panel only writes the message of a
step, so the gateway keeps a private one-message automation behind it, in its own
folder and without a key of the panel. A step may also start one of the panel's own.
"""

from typing import Any, Literal
from uuid import UUID

from apps.api.errors import ApiError
from apps.api.schemas import StrictSchema
from apps.broadcasts.services import content_graph, node_config
from apps.campaigns import selectors, services
from apps.campaigns.errors import CampaignsError
from apps.campaigns.models import EnrollmentStatus, Sequence, SequenceEnrollment, SequenceStatus, SequenceStep
from apps.channels import whatsapp_templates
from apps.flows import services as flows
from apps.flows.models import Flow, FlowStatus, FlowVersion
from apps.flows.triggers.entrypoints import connection_for_contact
from django.db import transaction
from django.http import Http404
from ninja import Field

from gateway import automations, content
from gateway.conversations import person
from gateway.models import ManagedAutomation

__all__ = [
    "STEP_FOLDER",
    "StepIn",
    "StepPatch",
    "add_person",
    "add_step",
    "change",
    "change_step",
    "create",
    "delete",
    "delete_step",
    "detail",
    "enrollment_out",
    "summary",
]

STEP_FOLDER = "Sequence steps"
TIME = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"


class DelayIn(StrictSchema):
    value: int = Field(ge=0)
    unit: Literal["minutes", "hours", "days"]


class WindowIn(StrictSchema):
    #: Empty: every day.
    days: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = Field([], max_length=7)
    start: str = Field(pattern=TIME)
    end: str = Field(pattern=TIME)
    #: The person's own time zone, where it is known.
    contact_timezone: bool = False


class StepPatch(StrictSchema):
    """Only what is given is changed. ``message``/``template`` and ``automation`` replace each other."""

    position: int | None = Field(None, ge=1, le=services.MAX_STEPS)
    delay: DelayIn | None = None
    #: ``null``: at any time.
    window: WindowIn | None = None
    message: content.MessageIn | None = None
    template: content.TemplateIn | None = None
    automation: str | None = Field(None, max_length=64)


class StepIn(StepPatch):
    #: The next free place. A repeated call finds it taken and adds nothing.
    position: int = Field(ge=1, le=services.MAX_STEPS)
    delay: DelayIn


def _locked(workspace: Any, pk: Any) -> Sequence:
    # ``no_key``: the worker may go on adding people to it.
    row = Sequence.objects.for_workspace(workspace).select_for_update(no_key=True).filter(pk=pk).first()
    if row is None:
        raise Http404("No such series.")
    return row


def _step(sequence: Sequence, pk: Any) -> SequenceStep:
    row = sequence.steps.select_related("flow").filter(pk=pk).first()
    if row is None:
        raise Http404("No such step.")
    return row


def private(flow: Flow) -> bool:
    return (
        flow.folder == STEP_FOLDER
        and not ManagedAutomation.objects.for_workspace(flow.workspace_id).filter(flow=flow).exists()
    )


def _publish(flow: Flow, user: Any) -> None:
    try:
        flows.publish(flow, user=user)
    except flows.FlowPlanLimitError as exc:
        raise ApiError(str(exc), code="plan_limit", status=409) from exc


def _window(window: WindowIn | None) -> dict[str, Any]:
    if window is None:
        return {"enabled": False}
    if window.start >= window.end:
        # Brightbean would ignore such a window and send at any time.
        raise ApiError("The window must end after it starts.", code="invalid_window", status=422)
    return {
        "enabled": True,
        "days": window.days,
        "from": window.start,
        "to": window.end,
        "use_contact_timezone": window.contact_timezone,
    }


def _config(workspace: Any, payload: StepPatch) -> dict[str, Any]:
    config: dict[str, Any] = {}
    if payload.message is not None:
        config = content.config_of(payload.message)
    if payload.template is not None:
        template, values = content.approved(workspace, payload.template)
        # Without words of its own the step says the template's, to people on other channels.
        text = whatsapp_templates.rendered_text(template, values)
        config.setdefault("blocks", [{"type": "text", "text": text}])
        config["whatsapp_template"] = {
            "template_id": str(template.pk),
            "reference": template.reference,
            "variables": [{"slot": slot, "value": value} for slot, value in values.items()],
        }
        found = flows.validate_graph(content_graph(config), platforms=())
        if not found.is_publishable:
            raise ApiError("The message is not valid.", code="invalid_message", status=422, validation=found.as_dict())
    return config


def _flow(sequence: Sequence, payload: StepPatch, current: Flow | None, *, user: Any) -> Flow | None:
    """The automation behind the step. ``None``: nothing about it was given."""
    written = payload.message is not None or payload.template is not None
    if written and payload.automation is not None:
        raise ApiError("Send a message or an automation, not both.", code="invalid_request", status=422)
    if payload.automation is not None:
        flow = automations.get(sequence.workspace, payload.automation)
        if flow.status != FlowStatus.ACTIVE:
            raise ApiError("Switch this automation on first.", code="not_live", status=409)
        return flow
    if not written:
        return None
    graph = content_graph(_config(sequence.workspace, payload))
    if current is not None and private(current):
        flows.save_draft(current, graph, user=user)
        flow = current
    else:
        flow = flows.create_flow(
            workspace=sequence.workspace, name=sequence.name, folder=STEP_FOLDER, user=user, graph=graph
        )
    _publish(flow, user)
    return flow


def _retire(flow: Flow) -> None:
    """Kept in the archive: people may still be in it, and it is the record of what was sent."""
    if private(flow):
        flows.archive_flow(flow)


def _free_name(workspace: Any, name: str, *, but: Any = None) -> None:
    rows = Sequence.objects.for_workspace(workspace).exclude(pk=but)
    if rows.filter(name__iexact=" ".join(name.split())).exists():
        raise ApiError("There is a series with this name.", code="name_taken", status=409)


def create(workspace: Any, name: str) -> Sequence:
    _free_name(workspace, name)
    return services.create_sequence(workspace, name=name)


def add_step(workspace: Any, pk: Any, payload: StepIn, *, user: Any) -> Sequence:
    with transaction.atomic():
        sequence = _locked(workspace, pk)
        if payload.position != sequence.steps.count() + 1:
            raise ApiError("A new step goes to the end. Load the series again.", code="position_taken", status=409)
        flow = _flow(sequence, payload, None, user=user)
        if flow is None:
            raise ApiError("A step needs a message or an automation.", code="invalid_request", status=422)
        services.add_step(
            sequence,
            flow=flow,
            delay_value=payload.delay.value,
            delay_unit=payload.delay.unit,
            send_window=_window(payload.window),
        )
    return sequence


def change_step(workspace: Any, pk: Any, step_pk: Any, payload: StepPatch, *, user: Any) -> Sequence:
    with transaction.atomic():
        sequence = _locked(workspace, pk)
        step = _step(sequence, step_pk)
        before = step.flow
        flow = _flow(sequence, payload, before, user=user)
        services.update_step(
            step,
            flow=flow,
            delay_value=payload.delay.value if payload.delay else None,
            delay_unit=payload.delay.unit if payload.delay else None,
            send_window=_window(payload.window) if "window" in payload.model_fields_set else None,
        )
        if flow is not None and flow.pk != before.pk:
            _retire(before)
        if payload.position is not None:
            if payload.position > sequence.steps.count():
                raise ApiError("There is no such place.", code="invalid_position", status=422)
            while step.position != payload.position:
                step = services.move_step(step, direction="up" if step.position > payload.position else "down")
    return sequence


def delete_step(workspace: Any, pk: Any, step_pk: Any) -> Sequence:
    with transaction.atomic():
        sequence = _locked(workspace, pk)
        step = _step(sequence, step_pk)
        if sequence.status == SequenceStatus.ACTIVE and sequence.steps.count() == 1:
            # Brightbean would go on taking people in and call them finished at once.
            raise ApiError("Pause the series before removing its last step.", code="last_step", status=409)
        services.delete_step(step)
        _retire(step.flow)
    return sequence


def change(workspace: Any, pk: Any, *, name: str | None, status: str | None, user: Any) -> Sequence:
    with transaction.atomic():
        sequence = _locked(workspace, pk)
        if name is not None:
            _free_name(workspace, name, but=sequence.pk)
            services.rename_sequence(sequence, name=name)
        if status is not None and status != sequence.status:
            if status == SequenceStatus.ACTIVE:
                _require_ready(sequence, user)
            try:
                services.set_status(sequence, status=status)
            except CampaignsError as exc:
                # An unknown status and a series without steps are ruled out by now.
                raise ApiError(str(exc), code="plan_limit", status=409) from exc
    return sequence


def _require_ready(sequence: Sequence, user: Any) -> None:
    """Every step can run. Archiving the project has switched them off."""
    steps = selectors.steps_for(sequence)
    if not steps:
        raise ApiError("Add a step first.", code="no_steps", status=409)
    for step in steps:
        if step.flow.status == FlowStatus.ACTIVE:
            continue
        if not private(step.flow):
            raise ApiError(
                "A step starts an automation that is off.", code="step_not_live", status=409, position=step.position
            )
        _publish(step.flow, user)


def delete(workspace: Any, pk: Any) -> None:
    with transaction.atomic():
        sequence = _locked(workspace, pk)
        behind = [step.flow for step in selectors.steps_for(sequence)]
        services.delete_sequence(sequence)
        for flow in behind:
            _retire(flow)


def add_person(workspace: Any, pk: Any, contact: Any, after: UUID | None) -> tuple[SequenceEnrollment, bool]:
    """``(place in the series, started)``. Nobody is started again unless ``after`` names their last run.

    Brightbean itself would start the person over on every call.
    """
    with transaction.atomic():
        sequence = _locked(workspace, pk)
        last = (
            SequenceEnrollment.objects.for_workspace(workspace)
            .filter(sequence=sequence, contact=contact)
            .order_by("-created_at", "-pk")
            .first()
        )
        if last is not None and (last.status == EnrollmentStatus.ACTIVE or last.pk != after):
            return last, False
        if sequence.status != SequenceStatus.ACTIVE:
            raise ApiError("Switch the series on first.", code="not_active", status=409)
        if connection_for_contact(contact) is None:
            raise ApiError("There is no channel to write to this person.", code="no_channel", status=409)
        return services.subscribe(sequence, contact, source="manual"), True


def enrollment_out(row: SequenceEnrollment) -> dict[str, Any]:
    return {
        "id": str(row.pk),
        "contact": person(row.contact),
        "status": row.status,
        "next_step": row.current_step if row.status == EnrollmentStatus.ACTIVE else None,
        "next_at": row.next_run_at.isoformat() if row.next_run_at else None,
        "last_at": row.last_sent_at.isoformat() if row.last_sent_at else None,
        "added_at": row.created_at.isoformat(),
    }


def summary(row: Any) -> dict[str, Any]:
    """``row`` comes from ``selectors.sequences_for``, which counts."""
    return {
        "id": str(row.pk),
        "name": row.name,
        "status": row.status,
        "steps_count": row.step_count,
        "people": {"active": row.subscriber_count, "started": row.enrolled_count, "completed": row.completed_count},
        "updated_at": row.updated_at.isoformat(),
    }


def detail(workspace: Any, pk: Any) -> dict[str, Any]:
    row = selectors.sequences_for(workspace).filter(pk=pk).first()
    if row is None:
        raise Http404("No such series.")
    steps = selectors.steps_for(row)
    behind = [step.flow_id for step in steps]
    keys = dict(
        ManagedAutomation.objects.for_workspace(workspace).filter(flow_id__in=behind).values_list("flow_id", "key")
    )
    graphs = dict(
        FlowVersion.objects.for_workspace(workspace)
        .filter(flow_id__in=behind)
        .order_by("version")
        .values_list("flow_id", "graph_json")
    )
    return {**summary(row), "steps": [_step_out(step, keys, graphs) for step in steps]}


def _step_out(step: Any, keys: dict[Any, str], graphs: dict[Any, Any]) -> dict[str, Any]:
    window = step.window
    own = step.flow_id not in keys and step.flow.folder == STEP_FOLDER
    config = node_config(graphs.get(step.flow_id)) if own else {}
    template = config.get("whatsapp_template")
    return {
        "id": str(step.pk),
        "position": step.position,
        "delay": {"value": step.delay_value, "unit": step.delay_unit},
        "window": {
            "days": window["days"],
            "start": window["from"],
            "end": window["to"],
            "contact_timezone": window["use_contact_timezone"],
        }
        if window["enabled"]
        else None,
        "message": content.message_out(config) if own else None,
        "template": {
            "id": template["template_id"],
            "variables": {row["slot"]: row["value"] for row in template.get("variables", [])},
        }
        if template
        else None,
        "automation": None if own else {"key": keys.get(step.flow_id), "name": step.flow.name},
        "live": step.flow.status == FlowStatus.ACTIVE,
        "waiting": step.waiting_count,
    }
