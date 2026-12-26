"""App configuration of the gateway: a panel's server drives Brightbean through it."""

from django.apps import AppConfig


class GatewayConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "gateway"
    label = "gateway"
    verbose_name = "Brightbean gateway"
