from datetime import timedelta

from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.dispatch import receiver
from django.utils import timezone


def _client_ip(request):
    if request is None:
        return None
    return request.META.get("REMOTE_ADDR") or None


def _record(request, user, username, succeeded):
    from base.models import LoginEvent

    LoginEvent.objects.create(user=user, username=(username or "")[:150], succeeded=succeeded,
                              ip_address=_client_ip(request))
    # Keep the table small: drop entries older than the retention period.
    LoginEvent.objects.filter(created_at__lt=timezone.now() - timedelta(days=LoginEvent.KEEP_DAYS)).delete()


@receiver(user_logged_in)
def on_user_login(sender, request, user, **kwargs):
    _record(request, user, user.username, True)


@receiver(user_login_failed)
def on_user_login_failed(sender, credentials, request=None, **kwargs):
    from django.contrib.auth.models import User

    username = (credentials or {}).get("username", "")
    user = User.objects.filter(username__iexact=username).first() if username else None
    _record(request, user, username, False)
