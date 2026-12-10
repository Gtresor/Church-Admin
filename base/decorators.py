from functools import wraps

from django.contrib import messages
from django.shortcuts import redirect


def staff_required(view_func):
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        if not request.user.is_staff:
            messages.error(request, "Staff access required.")
            return redirect("member_dashboard")
        return view_func(request, *args, **kwargs)

    return _wrapped


def superuser_required(view_func):
    """System administration pages: only superusers. Church staff are sent to the church dashboard."""
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        if not request.user.is_superuser:
            messages.error(request, "Only a system administrator (superuser) can open that page.")
            return redirect("admin_dashboard" if request.user.is_staff else "home")
        return view_func(request, *args, **kwargs)

    return _wrapped


def member_required(view_func):
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        if request.user.is_staff:
            return view_func(request, *args, **kwargs)
        if not hasattr(request.user, "member_account"):
            if pastor_officiant(request.user) is not None:
                return redirect("pastor_dashboard")
            messages.error(request, "Member profile not configured.")
            return redirect("logout")
        return view_func(request, *args, **kwargs)

    return _wrapped


def pastor_officiant(user):
    """The active officiant linked to this login, or None."""
    if not getattr(user, "is_authenticated", False):
        return None
    officiant = getattr(user, "officiant_profile", None)
    return officiant if officiant is not None and officiant.is_active else None


def pastor_required(view_func):
    """Pastor portal pages: the login must be linked to an active officiant."""
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        officiant = pastor_officiant(request.user)
        if officiant is None:
            messages.error(request, "This page is for pastors only.")
            return redirect("home")
        request.officiant = officiant
        return view_func(request, *args, **kwargs)

    return _wrapped
