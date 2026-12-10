from base.decorators import pastor_officiant
from base.models import ActivityLog


def notifications(request):
    if not request.user.is_authenticated:
        return {}

    if request.user.is_staff:
        unread_count = ActivityLog.objects.filter(is_read=False).count()
        recent = list(ActivityLog.objects.select_related("actor").filter(is_read=False).order_by("-created_at")[:5])
        if not recent:
            recent = list(ActivityLog.objects.select_related("actor").order_by("-created_at")[:5])
        return {
            "notif_unread_count": unread_count,
            "notif_recent": recent,
        }

    # Member and pastor notifications (both are keyed by the login)
    is_pastor = pastor_officiant(request.user) is not None
    try:
        qs = request.user.member_notifications
        unread_count = qs.filter(is_read=False).count()
        recent = list(qs.filter(is_read=False).order_by("-created_at")[:5])
        if not recent:
            recent = list(qs.order_by("-created_at")[:5])
        return {
            "member_notif_unread_count": unread_count,
            "member_notif_recent": recent,
            "is_pastor": is_pastor,
        }
    except Exception:
        return {"is_pastor": is_pastor}
