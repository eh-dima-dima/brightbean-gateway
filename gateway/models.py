"""What the management API has to remember.

``ManagedWorkspace``
    The boundary of the management token. The token reaches a workspace only
    through a row here, so a workspace somebody made by hand on this deployment
    stays out of its reach.

``ServiceAccount``
    The user the panel's writes are recorded under. Remembered by row, not by
    address: signup is open, so an address proves nothing.

``ManagedAutomation``
    The caller's own key for a flow. It makes a save idempotent: a retry after a
    lost answer updates the same flow instead of making a second one.

``ConnectAttempt``
    One Meta sign-in started from the panel. It holds the user token between the
    callback and the choice of an account, encrypted and for minutes.
"""

from apps.common.encryption import EncryptedTextField
from apps.common.models import BaseModel
from apps.common.scoping import WorkspaceScopedModel
from django.db import models

__all__ = ["ConnectAttempt", "DeadChannel", "ManagedAutomation", "ManagedWorkspace", "ServiceAccount"]


class ServiceAccount(BaseModel):
    user = models.OneToOneField("accounts.User", on_delete=models.PROTECT, related_name="+")

    class Meta:
        db_table = "gateway_service_account"

    def __str__(self) -> str:
        return str(self.user_id)


class DeadChannel(BaseModel):
    """A channel switched off while it needed a new sign-in. "Disabled" forgets that."""

    channel = models.OneToOneField("channels.ChannelConnection", on_delete=models.CASCADE, related_name="+")

    class Meta:
        db_table = "gateway_dead_channel"

    def __str__(self) -> str:
        return str(self.channel_id)


class ManagedWorkspace(BaseModel):
    key = models.CharField(max_length=64, unique=True, help_text="The panel's own id of the project.")
    workspace = models.OneToOneField("workspaces.Workspace", on_delete=models.CASCADE, related_name="managed")

    class Meta:
        db_table = "gateway_workspace"

    def __str__(self) -> str:
        return self.key


class ManagedAutomation(WorkspaceScopedModel):
    key = models.CharField(max_length=64)
    flow = models.OneToOneField("flows.Flow", on_delete=models.CASCADE, related_name="managed")

    class Meta:
        db_table = "gateway_automation"
        constraints = [
            models.UniqueConstraint(fields=["workspace", "key"], name="gateway_automation_unique_key"),
        ]

    def __str__(self) -> str:
        return self.key


class ConnectAttempt(WorkspaceScopedModel):
    platform = models.CharField(max_length=30)
    return_url = models.CharField(max_length=500)
    user_token = EncryptedTextField(blank=True, default="")
    #: Digest of the one-time ticket. The ticket itself travels only in the
    #: redirect to the browser that finished the sign-in.
    ticket_digest = models.CharField(max_length=64, blank=True, default="")
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "gateway_connect_attempt"

    def __str__(self) -> str:
        return f"{self.platform} {self.pk}"
