from django.apps import AppConfig


class TvSignageConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "tv_signage"
    verbose_name = "TV Señalización y Turnos"

    def ready(self) -> None:
        from tv_signage import signals  # noqa: F401
