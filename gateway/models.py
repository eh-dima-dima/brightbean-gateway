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

``Person``
    Somebody of the panel who may be given a conversation, under the panel's own key.
    Behind it stands a user of Brightbean nobody can sign in with.

``ImportPart``
    The answer to one stored part of an import, for a week. The part may bring people
    without an address, so a repeat after a lost answer must find that it was done.

``Profile``
    A name Meta gave for somebody whose first message is on its way to Brightbean.
    The database moves it into the new contact's card and deletes the row. Without a
    name the row says for a day that Meta has been asked.

``ConnectAttempt``
    One Meta sign-in started from the panel. It holds the user token between the
    callback and the choice of an account, encrypted and for minutes.
"""

from apps.common.encryption import EncryptedTextField
from apps.common.models import BaseModel
from apps.common.scoping import WorkspaceScopedModel
from django.db import models

__all__ = [
    "ConnectAttempt",
    "DeadChannel",
    "ImportPart",
    "ManagedAutomation",
    "ManagedWorkspace",
    "Person",
    "Profile",
    "ServiceAccount",
]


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


class Person(WorkspaceScopedModel):
    key = models.CharField(max_length=64)
    user = models.OneToOneField("accounts.User", on_delete=models.CASCADE, related_name="+")

    class Meta:
        db_table = "gateway_person"
        constraints = [models.UniqueConstraint(fields=["workspace", "key"], name="gateway_person_unique_key")]

    def __str__(self) -> str:
        return self.key


class ImportPart(WorkspaceScopedModel):
    token = models.UUIDField()
    result = models.JSONField(default=dict)

    class Meta:
        db_table = "gateway_import_part"
        constraints = [models.UniqueConstraint(fields=["workspace", "token"], name="gateway_import_part_unique_token")]

    def __str__(self) -> str:
        return str(self.token)


class Profile(BaseModel):
    channel = models.ForeignKey("channels.ChannelConnection", on_delete=models.CASCADE, related_name="+")
    platform_user_id = models.CharField(max_length=200)
    first_name = models.CharField(max_length=150, blank=True, default="")
    last_name = models.CharField(max_length=150, blank=True, default="")
    asking = models.BooleanField(default=False)
    #: Nobody asks Meta again before this. Afterwards the row is deleted.
    retry_at = models.DateTimeField()

    class Meta:
        db_table = "gateway_profile"
        constraints = [models.UniqueConstraint(fields=["channel", "platform_user_id"], name="gateway_profile_unique")]

    def __str__(self) -> str:
        return str(self.pk)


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
