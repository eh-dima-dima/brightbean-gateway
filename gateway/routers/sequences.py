"""Series: messages one after another, each some time after the last."""

from typing import Any, Literal
from uuid import UUID

from apps.api.schemas import StrictSchema
from apps.campaigns import selectors, services
from apps.campaigns.models import Sequence, SequenceEnrollment
from apps.common.shortcuts import get_scoped_object_or_404
from apps.contacts.models import Contact, ContactStatus
from ninja import Field, Query, Router, Status

from gateway import sequences
from gateway.conversations import clean
from gateway.workspaces import bind

router = Router(tags=["sequences"])

PAGE = 50


class NameIn(StrictSchema):
    name: str = Field(min_length=1, max_length=200)


class SequencePatch(StrictSchema):
    name: str | None = Field(None, min_length=1, max_length=200)
    #: ``draft`` is a pause: nobody new gets in, people inside go on.
    status: Literal["active", "draft"] | None = None


class PersonIn(StrictSchema):
    contact: UUID
    #: The ``id`` of the person's last run, to start them once more.
    after: UUID | None = None


@router.get("/projects/{project}/sequences", url_name="sequences", response=dict)
def list_sequences(
    request: Any,
    project: str,
    q: str = Query("", max_length=200),
    offset: int = Query(0, ge=0, le=1_000_000),
) -> Any:
    rows = selectors.sequences_for(bind(request, project), query=clean(q)).order_by("name", "pk")
    page = list(rows[offset : offset + PAGE + 1])
    return {
        "data": [sequences.summary(row) for row in page[:PAGE]],
        "next_offset": offset + PAGE if len(page) > PAGE else None,
    }


@router.post("/projects/{project}/sequences", url_name="sequence_create", response={201: dict})
def create(request: Any, project: str, payload: NameIn) -> Any:
    workspace = bind(request, project)
    return Status(201, sequences.detail(workspace, services.create_sequence(workspace, name=payload.name).pk))


@router.get("/projects/{project}/sequences/{uuid:sequence}", url_name="sequence", response=dict)
def get_sequence(request: Any, project: str, sequence: UUID) -> Any:
    return sequences.detail(bind(request, project), sequence)


@router.patch("/projects/{project}/sequences/{uuid:sequence}", url_name="sequence_update", response=dict)
def update(request: Any, project: str, sequence: UUID, payload: SequencePatch) -> Any:
    workspace = bind(request, project)
    sequences.change(workspace, sequence, name=payload.name, status=payload.status, user=request.user)
    return sequences.detail(workspace, sequence)


@router.delete("/projects/{project}/sequences/{uuid:sequence}", url_name="sequence_delete", response={204: None})
def delete(request: Any, project: str, sequence: UUID) -> Any:
    """With everybody's progress. Nobody inside gets another message."""
    sequences.delete(bind(request, project), sequence)
    return Status(204, None)


@router.post("/projects/{project}/sequences/{uuid:sequence}/steps", url_name="step_create", response={201: dict})
def add_step(request: Any, project: str, sequence: UUID, payload: sequences.StepIn) -> Any:
    workspace = bind(request, project)
    sequences.add_step(workspace, sequence, payload, user=request.user)
    return Status(201, sequences.detail(workspace, sequence))


@router.patch("/projects/{project}/sequences/{uuid:sequence}/steps/{uuid:step}", url_name="step_update", response=dict)
def update_step(request: Any, project: str, sequence: UUID, step: UUID, payload: sequences.StepPatch) -> Any:
    workspace = bind(request, project)
    sequences.change_step(workspace, sequence, step, payload, user=request.user)
    return sequences.detail(workspace, sequence)


@router.delete("/projects/{project}/sequences/{uuid:sequence}/steps/{uuid:step}", url_name="step_delete", response=dict)
def delete_step(request: Any, project: str, sequence: UUID, step: UUID) -> Any:
    workspace = bind(request, project)
    sequences.delete_step(workspace, sequence, step)
    return sequences.detail(workspace, sequence)


@router.get("/projects/{project}/sequences/{uuid:sequence}/people", url_name="sequence_people", response=dict)
def people(
    request: Any,
    project: str,
    sequence: UUID,
    status: Literal["active", "completed", "unsubscribed"] = "active",
    offset: int = Query(0, ge=0, le=1_000_000),
) -> Any:
    row = get_scoped_object_or_404(Sequence, bind(request, project), pk=sequence)
    rows = SequenceEnrollment.objects.for_workspace(row.workspace_id).filter(
        sequence=row, status=status, contact__status=ContactStatus.ACTIVE
    )
    total = rows.count()
    page = rows.select_related("contact").order_by("-created_at", "-pk")[offset : offset + PAGE]
    return {
        "data": [sequences.enrollment_out(entry) for entry in page],
        "total": total,
        "next_offset": offset + PAGE if offset + PAGE < total else None,
    }


def _contact(workspace: Any, pk: UUID) -> Contact:
    return get_scoped_object_or_404(Contact, workspace, pk=pk, status=ContactStatus.ACTIVE)


@router.post(
    "/projects/{project}/sequences/{uuid:sequence}/people",
    url_name="sequence_add",
    response={200: dict, 201: dict},
)
def add_person(request: Any, project: str, sequence: UUID, payload: PersonIn) -> Any:
    """201: the person starts at step 1. 200: they are or were in it already, nothing changes."""
    workspace = bind(request, project)
    row, started = sequences.add_person(workspace, sequence, _contact(workspace, payload.contact), payload.after)
    return Status(201 if started else 200, sequences.enrollment_out(row))


@router.delete(
    "/projects/{project}/sequences/{uuid:sequence}/people/{uuid:contact}",
    url_name="sequence_remove",
    response={204: None},
)
def remove_person(request: Any, project: str, sequence: UUID, contact: UUID) -> Any:
    """No further step. A message on its way still arrives."""
    workspace = bind(request, project)
    row = get_scoped_object_or_404(Sequence, workspace, pk=sequence)
    services.unsubscribe(row, _contact(workspace, contact))
    return Status(204, None)
