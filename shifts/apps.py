from django.apps import AppConfig


class ShiftsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "shifts"
    verbose_name = "Shift OS"

    def ready(self):
        from . import schema  # noqa: F401 — registers OpenApiAuthenticationExtension
        from . import signals  # noqa: F401
