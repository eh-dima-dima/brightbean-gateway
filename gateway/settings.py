from config.settings.production import *  # noqa: F403

from gateway.settings_common import extend

extend(globals())
