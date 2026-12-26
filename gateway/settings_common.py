"""What the gateway adds to Brightbean's own settings. Brightbean's files stay as they are."""

from typing import Any

import environ


def extend(settings: dict[str, Any]) -> None:
    env = environ.Env()
    settings["INSTALLED_APPS"] = [*settings["INSTALLED_APPS"], "gateway"]
    settings["ROOT_URLCONF"] = "gateway.urls"
    settings["MIDDLEWARE"] = [
        settings["MIDDLEWARE"][0],
        "gateway.compat.GatewayMiddleware",
        *settings["MIDDLEWARE"][1:],
    ]
    # Blank, or shorter than 32 characters, switches the API off.
    settings["MANAGEMENT_API_TOKEN"] = env("MANAGEMENT_API_TOKEN", default="").strip()
    # Where a Meta sign-in may send the browser back.
    settings["MANAGEMENT_API_RETURN_ORIGINS"] = env.list("MANAGEMENT_API_RETURN_ORIGINS", default=[])
    # Ask Meta for the names of Instagram and Messenger contacts, see gateway/names.py.
    settings["ASK_META_FOR_NAMES"] = env.bool("ASK_META_FOR_NAMES", default=False)
    # Brightbean inside the docker network. Meta's deliveries are handed on to it.
    settings["BRIGHTBEAN_URL"] = env("BRIGHTBEAN_URL", default="http://app:8000").rstrip("/")
    # Brightbean serves the static files. This process only names them, unhashed.
    settings["STORAGES"] = {
        **settings["STORAGES"],
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
