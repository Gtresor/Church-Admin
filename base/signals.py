from datetime import timedelta

from django.contrib.auth.models import User
from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.db.models.signals import post_save, pre_save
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


# Security emails: tell account owners when their password or email address changes.

@receiver(pre_save, sender=User)
def remember_account_changes(sender, instance, **kwargs):
    instance._security_notices = []
    if instance._state.adding or not instance.pk:
        return
    # set_password() keeps the new raw password in _password until the save; Django's automatic
    # hash upgrade on sign-in clears it first, so that does not count as a change.
    if getattr(instance, "_password", None) is not None:
        instance._security_notices.append(("password", None))
    old_email = User.objects.filter(pk=instance.pk).values_list("email", flat=True).first() or ""
    update_fields = kwargs.get("update_fields")
    if (old_email and old_email.strip().lower() != (instance.email or "").strip().lower()
            and (update_fields is None or "email" in update_fields)):
        instance._security_notices.append(("email", old_email))


@receiver(post_save, sender=User)
def send_account_change_emails(sender, instance, created, **kwargs):
    from base import notifications

    for kind, old_email in getattr(instance, "_security_notices", []):
        if kind == "password":
            notifications.send_password_changed(instance)
        else:
            notifications.send_email_changed(instance, old_email)
    instance._security_notices = []
