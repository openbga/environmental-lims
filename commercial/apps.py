from django.apps import AppConfig


class CommercialConfig(AppConfig):
    name = "commercial"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from . import field_collection_access  # noqa: F401
