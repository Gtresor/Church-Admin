from base.models import ActivityLog


def log(actor, action, category, description, audience=None):
    """One-liner activity logger for views. actor may be None. audience: who is notified (see ActivityLog)."""
    ActivityLog.objects.create(
        actor=actor,
        action=action,
        category=category,
        description=description,
        audience=audience or ActivityLog.audience_for(actor, action),
    )


def notify_member(person, category, message):
    """Create an in-app notification for the member account linked to `person`."""
    try:
        user = person.member_account.user
    except Exception:
        return
    from base.models import MemberNotification
    MemberNotification.objects.create(user=user, category=category, message=message)


def notify_officiant(officiant, message, category="system"):
    """In-app notification for the pastor login linked to an officiant (if any)."""
    user = getattr(officiant, "user", None) if officiant else None
    if user is None or not user.is_active:
        return
    from base.models import MemberNotification
    MemberNotification.objects.create(user=user, category=category, message=message)
