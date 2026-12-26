"""The API, and Meta's two return addresses.

Meta knows one return address per platform, on Brightbean's domain. The proxy
sends those two paths here. A sign-in of the panel is finished here; any other
goes to Brightbean's own page function, which runs the same way in this process.

Meta's deliveries for Instagram and Messenger can pass through too, see :mod:`gateway.names`.

Brightbean's routes are included so that links can be built from them.
:class:`gateway.compat.GatewayMiddleware` answers none of them.
"""

from apps.channels import views_instagram, views_messenger
from django.urls import include, path

from gateway.api import api
from gateway.connect import callback
from gateway.names import health, relay

urlpatterns = [
    path("api/manage/v1/", api.urls),
    path("channels/instagram/callback/", callback("instagram", views_instagram.instagram_callback)),
    path("channels/messenger/callback/", callback("messenger", views_messenger.messenger_oauth_callback)),
    path("webhooks/instagram/", relay, {"platform": "instagram"}),
    path("webhooks/messenger/", relay, {"platform": "messenger"}),
    path("healthz", health),
    path("", include("config.urls")),
]
