"""The management API: who gets in, what one save does, and who owns a sign-in."""

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from apps.channels import instagram_oauth, views_telegram
from apps.channels.models import ChannelConnection
from apps.channels.providers.exceptions import APIError
from apps.common.platforms import Platform
from apps.flows.models import Flow, Trigger
from apps.flows.portability import library
from django.test import Client
from tests.support import make_connection

pytestmark = pytest.mark.django_db

TOKEN = "t" * 40
PANEL = "https://panel.example.com"
BASE = "/api/manage/v1"


@pytest.fixture(autouse=True)
def _enabled(settings: Any) -> None:
    settings.MANAGEMENT_API_TOKEN = TOKEN
    settings.MANAGEMENT_API_RETURN_ORIGINS = [PANEL]


def call(method: str, path: str, body: Any = None, *, token: str = TOKEN) -> Any:
    extra: dict[str, Any] = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
    if body is not None:
        extra |= {"data": json.dumps(body), "content_type": "application/json"}
    return getattr(Client(), method)(f"{BASE}{path}", secure=True, **extra)


@pytest.fixture
def project() -> Any:
    from gateway.models import ManagedWorkspace

    assert call("put", "/projects/p1", {"name": "Alpha"}).status_code == 201
    return ManagedWorkspace.objects.get(key="p1").workspace


def automation(text: str = "Hello", *, keywords: tuple[str, ...] = ("price",), **extra: Any) -> dict[str, Any]:
    return {
        "name": "Price",
        "graph": {
            "schema": 1,
            "nodes": [
                {
                    "id": "n1",
                    "type": "send_message",
                    "position": {"x": 0, "y": 0},
                    "config": {"blocks": [{"type": "text", "text": text}]},
                }
            ],
            "edges": [],
        },
        "triggers": [
            {"type": "keyword", "config": {"keywords": [{"mode": "any_word", "text": word}]}} for word in keywords
        ],
        **extra,
    }


class TestAccess:
    @pytest.mark.parametrize("token", ["", "x" * 40])
    def test_a_missing_or_wrong_token_is_refused(self, token: str) -> None:
        assert call("get", "/schema", token=token).status_code == 401

    def test_a_short_configured_token_keeps_the_api_off(self, settings: Any) -> None:
        settings.MANAGEMENT_API_TOKEN = "short"
        assert call("get", "/schema", token="short").status_code == 401

    def test_a_workspace_made_by_hand_is_out_of_reach(self, tenancy: Any) -> None:
        assert call("get", f"/projects/{tenancy.workspace.pk}/channels").status_code == 404

    def test_one_projects_objects_are_not_reachable_from_another(self, project: Any) -> None:
        call("put", "/projects/p2", {"name": "Alpha"})
        channel = make_connection(project, platform=Platform.TELEGRAM)
        call("put", "/projects/p1/automations/a1", automation())
        assert call("delete", f"/projects/p2/channels/{channel.pk}").status_code == 404
        assert call("get", "/projects/p2/automations/a1").status_code == 404
        assert ChannelConnection.objects.for_workspace(project).count() == 1


class TestSave:
    def test_a_repeated_save_updates_one_flow_and_keeps_trigger_priority(self, project: Any) -> None:
        first = call("put", "/projects/p1/automations/a1", automation(activate=True)).json()
        call("put", "/projects/p1/automations/a2", automation(activate=True))
        second = call("put", "/projects/p1/automations/a1", automation("New", keywords=("cost",), activate=True)).json()

        assert second["status"] == "active"
        assert second["live_graph"]["nodes"][0]["config"]["blocks"][0]["text"] == "New"
        assert Flow.objects.for_workspace(project).count() == 2
        assert [t["priority"] for t in second["triggers"]] == [t["priority"] for t in first["triggers"]]
        assert second["triggers"][0]["config"]["keywords"][0]["text"] == "cost"

    def test_a_refused_activation_changes_nothing(self, project: Any) -> None:
        call("put", "/projects/p1/automations/a1", automation(activate=True))
        broken = automation(keywords=("cost",), activate=True)
        broken["graph"]["nodes"][0]["config"]["blocks"] = []
        answer = call("put", "/projects/p1/automations/a1", broken)

        assert answer.status_code == 422
        kept = call("get", "/projects/p1/automations/a1").json()
        assert kept["triggers"][0]["config"]["keywords"][0]["text"] == "price"
        assert kept["graph"]["nodes"][0]["config"]["blocks"]

    def test_a_draft_of_a_live_automation_leaves_the_live_one_alone(self, project: Any) -> None:
        call("put", "/projects/p1/automations/a1", automation(activate=True))
        saved = call("put", "/projects/p1/automations/a1", automation("Draft", keywords=("cost",))).json()

        assert saved["triggers_applied"] is False
        assert saved["graph"]["nodes"][0]["config"]["blocks"][0]["text"] == "Draft"
        assert saved["live_graph"]["nodes"][0]["config"]["blocks"][0]["text"] == "Hello"
        assert saved["triggers"][0]["config"]["keywords"][0]["text"] == "price"

    def test_a_trigger_switched_off_stays_off_after_activation(self, project: Any) -> None:
        body = automation(activate=True)
        body["triggers"][0]["enabled"] = False
        call("put", "/projects/p1/automations/a1", body)
        assert not Trigger.objects.for_workspace(project).get().enabled

    def test_offline_then_archive(self, project: Any) -> None:
        call("put", "/projects/p1/automations/a1", automation(activate=True))
        assert call("post", "/projects/p1/automations/a1/offline").json()["status"] == "offline"
        assert call("post", "/projects/p1/automations/a1/offline").status_code == 409
        assert call("post", "/projects/p1/automations/a1/archive").json()["status"] == "archived"


class TestImport:
    def test_every_shipped_template_can_be_planned(self, project: Any) -> None:
        for card in library.template_cards():
            document = call("get", f"/templates/{card.slug}").json()
            answer = call("post", "/projects/p1/automations/import", {"key": "t", "document": document})
            assert answer.status_code == 200, (card.slug, answer.json())
            texts = json.dumps(document)
            assert "{{first_name}}" not in texts and " ," not in texts, card.slug

    def test_a_template_greets_without_the_name(self, project: Any) -> None:
        texts = [json.dumps(call("get", f"/templates/{s}").json()) for s in ("event-reminder", "messenger-welcome")]
        assert "Tomorrow at 7pm. The link" in texts[0]
        assert "Hi! Thanks for messaging." in texts[1]

    def test_an_import_becomes_an_automation_and_exports_again(self, project: Any) -> None:
        call("put", "/projects/p1/automations/a1", automation())
        document = call("get", "/projects/p1/automations/a1/export").json()
        plan = call("post", "/projects/p1/automations/import", {"key": "b", "document": document}).json()
        body = {"key": "b", "document": document, "mapping": plan["mapping"]}

        made = call("post", "/projects/p1/automations/import", body)
        assert made.status_code == 201
        assert made.json()["data"][0]["status"] == "draft"
        assert call("post", "/projects/p1/automations/import", body).status_code == 409


class TestTelegram:
    def test_connects_and_never_returns_the_token(self, project: Any, monkeypatch: Any) -> None:
        monkeypatch.setattr(views_telegram.telegram, "get_me", lambda token: {"id": 7, "username": "shop_bot"})
        monkeypatch.setattr(views_telegram.telegram, "set_webhook", lambda *a, **k: None)
        body = {"fields": {"token": "7:secret-token"}}
        answer = call("post", "/projects/p1/channels/telegram/credentials", body)
        assert answer.status_code == 201
        assert answer.json()["channel"]["name"] == "@shop_bot"
        assert "secret-token" not in answer.content.decode()
        assert call("post", "/projects/p1/channels/telegram/credentials", body).status_code == 422


class TestInstagramSignIn:
    @pytest.fixture
    def ticket(self, project: Any, monkeypatch: Any) -> tuple[str, str]:
        monkeypatch.setenv("PLATFORM_INSTAGRAM_CONFIG_ID", "cfg")
        monkeypatch.setattr(instagram_oauth, "app_credentials", lambda workspace: ("app", "secret"))
        monkeypatch.setattr(instagram_oauth, "exchange_code_facebook", lambda **kwargs: "user-token")
        monkeypatch.setattr(
            instagram_oauth,
            "list_facebook_instagram_accounts",
            lambda token: [
                {"user_id": str(n), "username": f"shop{n}", "page_id": f"9{n}", "page_token": f"page-token-{n}"}
                for n in (1, 2)
            ],
        )
        started = call("post", "/projects/p1/channels/instagram/sign-in", {"return_url": f"{PANEL}/x?a=1"}).json()
        state = parse_qs(urlsplit(started["url"]).query)["state"][0]
        back = Client().get("/channels/instagram/callback/", {"state": state, "code": "c"}, secure=True)
        assert back["Location"].startswith(f"{PANEL}/x?a=1&")
        # A replayed callback cannot mint a second ticket.
        replay = Client().get("/channels/instagram/callback/", {"state": state, "code": "c"}, secure=True)
        assert replay.status_code == 404
        return started["attempt_id"], parse_qs(urlsplit(back["Location"]).query)["ticket"][0]

    def test_connects_only_the_chosen_account(self, project: Any, ticket: Any, monkeypatch: Any) -> None:
        monkeypatch.setattr("apps.channels.providers.messenger.graph_call", lambda *a, **k: {"success": True})
        attempt, secret = ticket
        listed = call("post", f"/projects/p1/sign-ins/{attempt}/accounts", {"ticket": secret})
        assert [row["name"] for row in listed.json()["data"]] == ["@shop1", "@shop2"]
        assert "page-token" not in listed.content.decode()

        done = call("post", f"/projects/p1/sign-ins/{attempt}/finish", {"ticket": secret, "account_id": "2"})
        assert done.status_code == 201
        assert list(ChannelConnection.objects.for_workspace(project).values_list("external_id", flat=True)) == ["2"]
        again = call("post", f"/projects/p1/sign-ins/{attempt}/finish", {"ticket": secret, "account_id": "1"})
        assert again.status_code == 404

    def test_a_refused_subscription_is_an_error_not_a_connected_channel(
        self, project: Any, ticket: Any, monkeypatch: Any
    ) -> None:
        def refuse(*args: Any, **kwargs: Any) -> None:
            raise APIError("no")

        monkeypatch.setattr("apps.channels.providers.messenger.graph_call", refuse)
        attempt, secret = ticket
        done = call("post", f"/projects/p1/sign-ins/{attempt}/finish", {"ticket": secret, "account_id": "1"})
        assert done.status_code == 422
        assert not ChannelConnection.objects.for_workspace(project).exists()

    def test_a_wrong_ticket_or_another_project_is_a_404(self, ticket: Any) -> None:
        attempt, secret = ticket
        call("put", "/projects/p2", {"name": "Beta"})
        assert call("post", f"/projects/p1/sign-ins/{attempt}/accounts", {"ticket": "x"}).status_code == 404
        assert call("post", f"/projects/p2/sign-ins/{attempt}/accounts", {"ticket": secret}).status_code == 404

    @pytest.mark.parametrize("url", ["https://evil.example/x", "https://panel.example.com@evil.example/"])
    def test_only_the_panels_origin_may_receive_the_browser(self, project: Any, url: str) -> None:
        answer = call("post", "/projects/p1/channels/instagram/sign-in", {"return_url": url})
        assert answer.status_code == 422
