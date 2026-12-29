"""Workspaces the panel owns, and the one lookup every route goes through."""

from contextlib import suppress
from typing import Any
from uuid import uuid4

from apps.accounts.models import User
from apps.billing.entitlements import check_can_add_workspace, organization_locked
from apps.broadcasts.models import LIVE_STATUSES, Broadcast
from apps.broadcasts.services import BroadcastError, cancel_broadcast
from apps.campaigns.models import Sequence, SequenceStatus
from apps.channels.models import ChannelConnection, ConnectionStatus
from apps.flows import services as flows
from apps.flows.models import Flow, FlowStatus
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.members.roles import OrgRole, WorkspaceRole
from apps.notifications.models import NotificationSetting
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace
from django.db import connection, transaction
from django.http import Http404

from gateway.models import DeadChannel, ManagedWorkspace, ServiceAccount

__all__ = ["archive_workspace", "bind", "disable_channel", "ensure_workspace", "lock_workspace", "service_user"]

ORGANIZATION_NAME = "Panel"
#: Hours of a delay or a series are read in this zone unless a project names its own.
TIME_ZONE = "Europe/Berlin"
#: Serialises project writes, so two first calls cannot make two of anything.
_LOCK_ID = 0x6D67_6D74


def service_user() -> User:
    """The account the panel's writes are recorded under."""
    row = ServiceAccount.objects.select_related("user").first()
    if row is not None:
        return row.user
    # A random address nobody can register first. ``.invalid`` never resolves
    # (RFC 2606), so no reset mail can arrive, and there is no usable password.
    user = User.objects.create_user(f"panel-{uuid4().hex}@management.invalid", name="Panel")
    NotificationSetting.objects.create(user=user, email_enabled=False)
    ServiceAccount.objects.create(user=user)
    return user


def _organization(user: User) -> Organization:
    membership = OrgMembership.objects.filter(user=user, org_role=OrgRole.OWNER).select_related("organization").first()
    if membership is not None:
        return membership.organization
    organization = Organization.objects.create(name=ORGANIZATION_NAME, default_timezone=TIME_ZONE)
    OrgMembership.objects.create(user=user, organization=organization, org_role=OrgRole.OWNER)
    return organization


@transaction.atomic
def ensure_workspace(key: str, *, name: str, timezone: str = "") -> tuple[Workspace, bool]:
    """The workspace behind ``key``, made on the first call. ``(workspace, created)``."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_LOCK_ID])
    managed = ManagedWorkspace.objects.select_related("workspace__organization").filter(key=key).first()
    label = _label(name, key)
    if managed is not None:
        # Workspace before organization, the order an activation takes them in.
        workspace = Workspace.objects.select_for_update(no_key=True, of=("self",)).get(pk=managed.workspace_id)
        workspace.name = label
        workspace.timezone = timezone or workspace.timezone
        with organization_locked(workspace.organization):
            if workspace.is_archived:
                check_can_add_workspace(workspace.organization)
                workspace.is_archived = False
            workspace.save(update_fields=["name", "timezone", "is_archived", "updated_at"])
        return workspace, False

    user = service_user()
    organization = _organization(user)
    with organization_locked(organization):
        check_can_add_workspace(organization)
        workspace = Workspace.objects.create(organization=organization, name=label, timezone=timezone)
        WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role=WorkspaceRole.ADMIN)
    ManagedWorkspace.objects.create(key=key, workspace=workspace)
    return workspace, True


def archive_workspace(workspace: Workspace) -> None:
    """Archive, and make sure nothing keeps answering customers.

    ``is_archived`` alone only hides a workspace: webhooks and the flow engine do
    not look at it, and afterwards the panel could no longer reach the
    automations to stop them. Nothing is switched back on by a later PUT.

    Not one transaction, on purpose: ``take_offline`` must not hold a flow while
    it waits for running conversations. The archive mark comes last, so a call
    that failed halfway can simply be repeated.
    """
    for channel in ChannelConnection.objects.for_workspace(workspace).exclude(status=ConnectionStatus.DISABLED):
        disable_channel(channel)
    for flow in Flow.objects.for_workspace(workspace).filter(status=FlowStatus.ACTIVE):
        # A broadcast's own flow is not one to take offline; its channel is off.
        with suppress(flows.FlowNotLiveError):
            flows.take_offline(flow)
    with transaction.atomic():
        # A call to send holds the workspace: afterwards its broadcast is here to be seen.
        Workspace.objects.select_for_update(no_key=True).get(pk=workspace.pk)
        for broadcast in Broadcast.objects.for_workspace(workspace).filter(status__in=LIVE_STATUSES):
            # It may have finished since the line above.
            with suppress(BroadcastError):
                cancel_broadcast(broadcast)
    # Its steps are off now, so people would walk through it and get nothing.
    Sequence.objects.for_workspace(workspace).filter(status=SequenceStatus.ACTIVE).update(status=SequenceStatus.DRAFT)
    workspace.is_archived = True
    workspace.save(update_fields=["is_archived", "updated_at"])


def disable_channel(channel: ChannelConnection) -> None:
    """Off. A channel that needed a new sign-in is remembered as such."""
    if channel.status == ConnectionStatus.NEEDS_REAUTH:
        DeadChannel.objects.get_or_create(channel=channel)
    channel.status = ConnectionStatus.DISABLED
    channel.save(update_fields=["status", "updated_at"])


def lock_workspace(workspace: Any) -> None:
    """Hold the workspace row for a write, or 404 when it was archived meanwhile.

    ``no_key`` lets inbound messages keep inserting rows that point at it.
    """
    if type(workspace).objects.select_for_update(no_key=True).get(pk=workspace.pk).is_archived:
        raise Http404("No such project.")


def _label(name: str, key: str) -> str:
    """Names are unique per organization and two projects may share one."""
    suffix = f" [{key}]"
    return f"{name.strip()[: 100 - len(suffix)]}{suffix}"


def bind(request: Any, key: str) -> Any:
    """Resolve ``key`` and put the workspace on the request, or 404.

    Unknown, foreign and archived answer alike.
    """
    managed = (
        ManagedWorkspace.objects.select_related("workspace__organization")
        .filter(key=key, workspace__is_archived=False)
        .first()
    )
    if managed is None:
        raise Http404("No such project.")
    request.workspace = managed.workspace
    request.user = service_user()
    return managed.workspace
