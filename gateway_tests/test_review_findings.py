"""Cases an independent review found: each one failed quietly before."""

from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from apps.accounts.models import User
from apps.billing.entitlements import PlanLimitError
from apps.channels import messenger_oauth, views_email, views_messenger, views_sms, views_whatsapp
from apps.channels.models import ChannelConnection, ConnectionStatus
from apps.common.platforms import Platform
from apps.flows.models import Flow, FlowStatus
from django.test import Client
from django.utils import timezone
from tests.support import make_connection

from gateway import connect, workspaces
from gateway.models import ConnectAttempt, ManagedWorkspace
from gateway_tests.test_management_api import PANEL, _enabled, automation, call, project  # noqa: F401

pytestmark = pytest.mark.django_db
P = "/projects/p1"


def ref_automation(ref: str, **extra: Any) -> dict[str, Any]:
    return {**automation(), "triggers": [{"type": "ref_url", "config": {"ref": ref}}], **extra}


class TestProjects:
    def test_an_address_registered_by_a_stranger_owns_nothing(self) -> None:
        stranger = User.objects.create_user("panel-service@management.invalid", password="Their-own-1")
        call("put", P, {"name": "Alpha"})
        workspace = ManagedWorkspace.objects.get(key="p1").workspace
        assert not workspace.memberships.filter(user=stranger).exists()
        assert not workspaces.service_user().has_usable_password()
        assert workspaces.service_user() == workspaces.service_user()

    def test_archiving_stops_the_automations_and_channels(self, project: Any) -> None:  # noqa: F811
        make_connection(project, platform=Platform.TELEGRAM)
        assert call("put", f"{P}/automations/a1", automation(activate=True)).json()["status"] == "active"
        assert call("delete", P).status_code == 204
        assert Flow.objects.for_workspace(project).get().status == FlowStatus.OFFLINE
        assert ChannelConnection.objects.for_workspace(project).get().status == ConnectionStatus.DISABLED
        # Back in reach, and still quiet.
        assert call("put", P, {"name": "Alpha"}).status_code == 200
        assert call("get", f"{P}/automations/a1").json()["status"] == "offline"

    def test_the_plan_limit_holds_for_a_new_project_and_a_restored_one(self, project: Any, monkeypatch: Any) -> None:  # noqa: F811
        def full(organization: Any) -> None:
            raise PlanLimitError("Your plan is full.", code="plan_workspaces")

        call("delete", P)
        monkeypatch.setattr(workspaces, "check_can_add_workspace", full)
        assert call("put", "/projects/p2", {"name": "Beta"}).status_code == 422
        assert call("put", P, {"name": "Alpha"}).status_code == 422
        project.refresh_from_db()
        assert project.is_archived

    def test_an_unknown_time_zone_is_refused(self) -> None:
        assert call("put", P, {"name": "Alpha", "timezone": "Mars/Base"}).status_code == 422


class TestChannels:
    def test_switching_on_again_takes_the_plan_check(self, project: Any, monkeypatch: Any) -> None:  # noqa: F811
        row = make_connection(project, platform=Platform.TELEGRAM)
        url = f"{P}/channels/{row.pk}"
        assert call("patch", url, {"enabled": False}).json()["status"] == "disabled"
        monkeypatch.setattr("gateway.routers.projects.plan_refusal", lambda workspace: "Full.")
        assert call("patch", url, {"enabled": True}).status_code == 409
        monkeypatch.undo()

    @pytest.mark.parametrize("archived", [False, True])
    def test_a_dead_token_cannot_be_switched_back_to_active(self, project: Any, archived: bool) -> None:  # noqa: F811
        url = f"{P}/channels/{make_connection(project, platform=Platform.TELEGRAM).pk}"
        ChannelConnection.objects.for_workspace(project).update(status=ConnectionStatus.NEEDS_REAUTH)
        if archived:
            call("delete", P)
            call("put", P, {"name": "Alpha"})
        else:
            assert call("patch", url, {"enabled": False}).json()["status"] == "disabled"
        assert call("patch", url, {"enabled": True}).status_code == 409

    @pytest.mark.parametrize(
        ("platform", "fields"),
        [
            ("sms", {"account_sid": "AC" + "0" * 32, "auth_token": "secret-value", "from_number": "+15551234567"}),
            ("whatsapp", {"waba_id": "1", "phone_number_id": "2", "access_token": "secret-value"}),
            ("email", {"provider": "resend", "from_address": "hi@example.com", "api_key": "secret-value"}),
        ],
    )
    def test_pasted_credentials_still_fit_the_pages_functions(
        self,
        project: Any,  # noqa: F811
        monkeypatch: Any,
        platform: str,
        fields: dict[str, str],
    ) -> None:
        """These are private functions of the pages, so an upstream rename has to fail here."""
        monkeypatch.setattr(views_sms.sms, "fetch_account", lambda *a: {})
        monkeypatch.setattr(views_sms.sms, "fetch_number", lambda *a: {})
        monkeypatch.setattr(views_whatsapp.whatsapp, "verify_phone_number", lambda *a: {"verified_name": "Shop"})
        monkeypatch.setattr(views_whatsapp.whatsapp, "subscribe_app", lambda *a: None)
        monkeypatch.setattr(views_email.email_backends, "verify_credentials", lambda connection: None)
        answer = call("post", f"{P}/channels/{platform}/credentials", {"fields": fields})
        assert answer.status_code == 201, answer.content
        assert answer.json()["channel"]["platform"] == platform
        assert "secret-value" not in answer.content.decode()


class TestAutomations:
    def test_two_automations_cannot_share_a_link(self, project: Any) -> None:  # noqa: F811
        assert call("put", f"{P}/automations/a1", ref_automation("spring")).status_code == 200
        assert call("put", f"{P}/automations/a1", ref_automation("spring")).status_code == 200
        taken = call("put", f"{P}/automations/a2", ref_automation("spring"))
        assert (taken.status_code, taken.json()["error"]["code"]) == (422, "duplicate_ref")

    def test_a_rule_naming_an_unknown_tag_is_refused(self, project: Any) -> None:  # noqa: F811
        filters = {"op": "and", "rules": [{"source": "tag", "key": str(uuid4()), "operator": "has"}]}
        rule = {"type": "rule", "config": {"event": "contact_created", "filters": filters}}
        answer = call("put", f"{P}/automations/a1", {**automation(), "triggers": [rule]})
        assert (answer.status_code, answer.json()["error"]["code"]) == (422, "refused")

    def test_a_malformed_channel_id_is_a_422(self, project: Any) -> None:  # noqa: F811
        body = automation()
        body["triggers"][0]["connection_id"] = "abc"
        assert call("put", f"{P}/automations/a1", body).status_code == 422

    def test_a_save_that_raced_an_archive_changes_nothing(self, project: Any, monkeypatch: Any) -> None:  # noqa: F811
        type(project).objects.filter(pk=project.pk).update(is_archived=True)
        monkeypatch.setattr("gateway.routers.automations.bind", lambda request, key: project)
        monkeypatch.setattr("django.http.HttpRequest.user", None, raising=False)
        assert call("put", f"{P}/automations/a1", automation(activate=True)).status_code == 404
        assert not Flow.objects.for_workspace(project).exists()

    def test_restore_touches_only_an_archived_one(self, project: Any) -> None:  # noqa: F811
        call("put", f"{P}/automations/a1", automation(activate=True))
        call("post", f"{P}/automations/a1/offline")
        assert call("post", f"{P}/automations/a1/restore").json()["status"] == "offline"
        call("post", f"{P}/automations/a1/archive")
        assert call("post", f"{P}/automations/a1/restore").json()["status"] == "draft"


class TestSignIn:
    def test_instagram_without_its_configuration_says_so(self, project: Any, monkeypatch: Any) -> None:  # noqa: F811
        monkeypatch.delenv("PLATFORM_INSTAGRAM_CONFIG_ID", raising=False)
        answer = call("post", f"{P}/channels/instagram/sign-in", {"return_url": PANEL})
        assert (answer.status_code, answer.json()["error"]["code"]) == (503, "not_configured")

    @pytest.fixture
    def started(self, project: Any, monkeypatch: Any) -> tuple[str, str]:  # noqa: F811
        monkeypatch.setattr(views_messenger, "_app_credentials", lambda w: {"client_id": "a", "client_secret": "s"})
        monkeypatch.setattr(messenger_oauth, "exchange_code", lambda **kwargs: "user-token")
        page = messenger_oauth.MetaPage(id="77", name="Shop", access_token="page-token")
        monkeypatch.setattr(messenger_oauth, "list_pages", lambda token: [page])
        monkeypatch.setattr("apps.channels.providers.messenger.graph_call", lambda *a, **k: {"success": True})
        answer = call("post", f"{P}/channels/messenger/sign-in", {"return_url": PANEL}).json()
        return answer["attempt_id"], parse_qs(urlsplit(answer["url"]).query)["state"][0]

    @staticmethod
    def back(state: str, **query: str) -> dict[str, list[str]]:
        answer = Client().get("/channels/messenger/callback/", {"state": state, **query}, secure=True)
        return parse_qs(urlsplit(answer["Location"]).query)

    def test_messenger_connects_and_reconnects(self, project: Any, started: Any) -> None:  # noqa: F811
        attempt, state = started
        ticket = self.back(state, code="c")["ticket"][0]
        body = {"ticket": ticket, "account_id": "77"}
        assert call("post", f"{P}/sign-ins/{attempt}/finish", body).status_code == 201
        row = ChannelConnection.objects.for_workspace(project).get()
        ChannelConnection.objects.for_workspace(project).update(status=ConnectionStatus.NEEDS_REAUTH)

        again = call("post", f"{P}/channels/messenger/sign-in", {"return_url": PANEL}).json()
        ticket = self.back(parse_qs(urlsplit(again["url"]).query)["state"][0], code="c")["ticket"][0]
        done = call("post", f"{P}/sign-ins/{again['attempt_id']}/finish", {"ticket": ticket, "account_id": "77"})
        assert done.json()["channel"]["id"] == str(row.pk)
        assert done.json()["channel"]["status"] == "active"

    def test_a_refused_connect_gives_the_ticket_back(self, started: Any, monkeypatch: Any) -> None:
        attempt, state = started
        body = {"ticket": self.back(state, code="c")["ticket"][0], "account_id": "77"}
        with monkeypatch.context() as patch:
            patch.setattr(connect, "_connect_messenger", lambda request, chosen: "Meta said no.")
            assert call("post", f"{P}/sign-ins/{attempt}/finish", body).status_code == 422
        assert call("post", f"{P}/sign-ins/{attempt}/finish", body).status_code == 201

    def test_a_cancelled_sign_in_has_no_ticket(self, started: Any) -> None:
        assert self.back(started[1], error="access_denied")["status"] == ["cancelled"]

    def test_an_expired_attempt_is_refused_and_swept(self, started: Any) -> None:
        attempt, state = started
        ticket = self.back(state, code="c")["ticket"][0]
        # Cross-tenant on purpose: the row is aged, not read.
        ConnectAttempt.objects.unscoped().update(created_at=timezone.now() - timedelta(minutes=16))
        assert call("post", f"{P}/sign-ins/{attempt}/accounts", {"ticket": ticket}).status_code == 404
        assert connect.prune_attempts() == 1

    def test_a_state_of_the_pages_goes_to_the_pages(self) -> None:
        answer = Client().get("/channels/messenger/callback/", {"state": "theirs", "code": "c"}, secure=True)
        assert "/accounts/login/" in answer["Location"]
