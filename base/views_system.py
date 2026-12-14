"""
System administration (superusers only): accounts and access, sign-in security, configuration,
backups and storage. Church operations live on the church dashboard (admin_dashboard).
"""
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import FileResponse, Http404
from django.shortcuts import redirect, render
from django.utils import timezone

from ._log import log
from .decorators import superuser_required
from .models import ActivityLog, LoginEvent
from .services import system_health


@login_required
@superuser_required
def system_dashboard(request):
	return render(request, "admin/system_dashboard.html", {
		"stats": system_health.account_stats(),
		"admins": system_health.admin_accounts(),
		"storage": system_health.storage_stats(),
		"recent_logins": LoginEvent.objects.select_related("user")[:8],
		"recent_activity": system_health.recent_admin_activity(),
		"stale_days": system_health.STALE_ADMIN_DAYS,
		"backups_kept": system_health.BACKUPS_KEPT,
	})


@login_required
@superuser_required
def system_analytics(request):
	checks = system_health.configuration_checks()
	return render(request, "admin/system_analytics.html", {
		"checks": checks,
		"failing_checks": sum(1 for c in checks if not c.ok),
		"attention": system_health.attention_items(),
	})


@login_required
@superuser_required
def system_backup(request):
	if request.method != "POST":
		raise Http404
	try:
		target, skipped = system_health.create_backup()
	except Exception as exc:  # noqa: BLE001 - shown to the administrator, nothing else to do
		messages.error(request, f"Backup failed: {exc}")
		return redirect("system_dashboard")
	log(request.user, "backup", ActivityLog.CAT_AUTH, f"Database backup created: {target.name}.",
		audience=ActivityLog.AUDIENCE_SYSTEM)
	messages.success(request, f"Backup saved as {target.name} (database and uploaded files). Download it below and "
					 "keep a copy somewhere other than this computer.")
	if skipped:
		shown = ", ".join(name.removeprefix("media/") for name in skipped[:5])
		more = f" and {len(skipped) - 5} more" if len(skipped) > 5 else ""
		messages.warning(request, f"{len(skipped)} uploaded file(s) could not be read and are not in this backup: "
						 f"{shown}{more}. If the project is in OneDrive, make sure these files are downloaded to this "
						 "computer (right-click the media folder, 'Always keep on this device'), then back up again. "
						 "The full list is in RESTORE.txt inside the zip.")
	return redirect("system_dashboard")


@login_required
@superuser_required
def system_backup_download(request, name):
	backups = {b["name"] for b in system_health.list_backups()}
	if name not in backups:  # only files from the list: no path tricks
		raise Http404
	log(request.user, "download", ActivityLog.CAT_AUTH, f"Database backup downloaded: {name}.",
		audience=ActivityLog.AUDIENCE_SYSTEM)
	return FileResponse(open(system_health.backup_dir() / name, "rb"), as_attachment=True, filename=name)


@login_required
@superuser_required
def system_login_history(request):
	events = LoginEvent.objects.select_related("user")
	result = request.GET.get("result", "all")
	if result == "failed":
		events = events.filter(succeeded=False)
	elif result == "success":
		events = events.filter(succeeded=True)
	query = request.GET.get("q", "").strip()
	if query:
		events = events.filter(username__icontains=query)
	days = request.GET.get("days", "30")
	if days in {"1", "7", "30"}:
		events = events.filter(created_at__gte=timezone.now() - timedelta(days=int(days)))
	params = request.GET.copy()
	params.pop("page", None)
	return render(request, "admin/login_history.html", {
		"page_obj": Paginator(events, 25).get_page(request.GET.get("page")),
		"result": result, "q": query, "days": days,
		"page_query": params.urlencode(),
		"keep_days": LoginEvent.KEEP_DAYS,
	})
