from django.apps import AppConfig


def _watch_env_file(sender, **kwargs):
    """Restart the development server when .env is saved, so new settings (e.g. the email password) apply."""
    from django.conf import settings

    sender.extra_files.add(settings.BASE_DIR / ".env")


class BaseConfig(AppConfig):
    name = "base"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        import base.signals  # noqa: F401
        from django.utils.autoreload import autoreload_started

        autoreload_started.connect(_watch_env_file)
