"""What is special about standing beside Brightbean instead of inside it."""

import ast
import inspect
from typing import Any

import pytest
from apps.channels.models import ChannelConnection
from apps.channels.tests.test_plan_sites import _calls_guard, _constructs_connection
from apps.common.platforms import Platform
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import Client
from tests.support import make_connection

from gateway import connect
from gateway.models import DeadChannel
from gateway_tests.test_management_api import _enabled, call, project  # noqa: F401

pytestmark = pytest.mark.django_db


def test_an_updated_brightbean_stops_everything_but_the_health_check() -> None:
    assert call("get", "/schema").status_code == 200
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO django_migrations (app, name, applied) VALUES ('flows', '9999_new', now())")
    answer = call("get", "/schema")
    assert (answer.status_code, answer.json()["error"]["code"]) == (503, "brightbean_changed")
    for platform in ("instagram", "messenger"):
        assert Client().get(f"/channels/{platform}/callback/", secure=True).status_code == 503
    assert Client().get("/healthz").status_code == 200
    with pytest.raises(CommandError, match="flows.9999_new"):
        call_command("check_brightbean")


def test_missing_tables_of_the_gateway_count_as_not_ready() -> None:
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM django_migrations WHERE app = 'gateway'")
    assert call("get", "/schema").status_code == 503


@pytest.mark.parametrize("path", ["/", "/admin/", "/accounts/login/", "/api/v1/contacts", "/webhooks/telegram/"])
def test_brightbeans_own_pages_are_not_served(path: str) -> None:
    assert Client().get(path, secure=True).status_code == 404


def test_brightbean_can_delete_a_row_the_gateway_points_at(project: Any) -> None:  # noqa: F811
    channel = make_connection(project, platform=Platform.TELEGRAM)
    DeadChannel.objects.create(channel=channel)
    # As Brightbean's process does it: without knowing the gateway's tables.
    rows = ChannelConnection.objects.for_workspace(project).filter(pk=channel.pk)
    rows._raw_delete(rows.db)
    assert not DeadChannel.objects.exists()


def test_connecting_an_account_checks_the_plan() -> None:
    tree = ast.parse(inspect.getsource(connect))
    assert _constructs_connection(tree)
    assert _calls_guard(tree)
