"""
What the system administrator (superuser) needs to see: who can sign in and with what rights,
suspicious sign-in activity, risky configuration, backups and storage.
Church work (requests, services, certificates) stays on the church dashboard.
"""
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import Count, Max, Q
from django.utils import timezone

from base.models import ActivityLog, DeletedRecord, LoginEvent, MemberAccount, Officiant

FAILED_LOGIN_ALERT = 5          # failed attempts for one username within 24 hours
STALE_ADMIN_DAYS = 90           # admin rights unused this long should be reviewed
UNUSED_ACCOUNT_DAYS = 14        # accounts never signed into after this long
BACKUP_MAX_AGE_DAYS = 7
BACKUPS_KEPT = 10


@dataclass
class Check:
	label: str
	ok: bool
	detail: str
	fix: str = ""


# ---------------------------------------------------------------------------
# Backups (<project>/backups): one zip with the database and every uploaded file
# ---------------------------------------------------------------------------

BACKUP_PATTERNS = ("backup-*.zip", "db-*.sqlite3")  # db-*.sqlite3: older database-only backups

RESTORE_NOTE = """Church records system backup, made {when}.

Contents
  db.sqlite3   the database (every record, account and the activity log)
  media/       uploaded files: certificates, QR codes, photos, health and civil documents, signatures

How to restore
  1. Stop the web server.
  2. Keep a copy of the current db.sqlite3 and media folder, in case you need them.
  3. Put db.sqlite3 from this zip in the project folder, replacing the old one.
  4. Put the media folder from this zip in the project folder, replacing the old one.
  5. Start the server again and sign in to check the records.

This file holds personal data. Store it somewhere safe and away from this computer.
"""


def backup_dir():
	return Path(settings.BASE_DIR) / "backups"


def list_backups():
	folder = backup_dir()
	if not folder.exists():
		return []
	files = {f for pattern in BACKUP_PATTERNS for f in folder.glob(pattern)}
	files = sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)
	return [
		{"name": f.name, "size": f.stat().st_size, "has_files": f.suffix == ".zip",
		 "when": datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.get_current_timezone())}
		for f in files
	]


def _copy_database(target):
	"""SQLite's online backup: a consistent copy, safe while the site is in use."""
	db = settings.DATABASES["default"]
	if db["ENGINE"] != "django.db.backends.sqlite3":
		raise RuntimeError("Built-in backups only support the SQLite database.")
	if connection.in_atomic_block:
		raise RuntimeError("A backup cannot run inside a database transaction.")
	connection.ensure_connection()
	copy = sqlite3.connect(str(target))
	try:
		connection.connection.backup(copy)
	finally:
		copy.close()


def create_backup():
	"""
	Zip a safe copy of the database with every uploaded file, keeping the newest BACKUPS_KEPT backups.
	Returns (path of the zip, uploaded files that could not be read and were left out).
	"""
	import tempfile
	import zipfile

	folder = backup_dir()
	folder.mkdir(exist_ok=True)
	now = timezone.localtime()
	target = folder / f"backup-{now:%Y%m%d-%H%M%S}.zip"
	partial = target.with_suffix(".zip.part")  # never listed, so a half-written zip is never offered
	media_root = Path(settings.MEDIA_ROOT)
	with tempfile.TemporaryDirectory() as work:
		db_copy = Path(work) / "db.sqlite3"
		_copy_database(db_copy)
		try:
			with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
				archive.write(db_copy, "db.sqlite3")
				skipped = []
				if media_root.exists():
					for path in sorted(media_root.rglob("*")):
						if not path.is_file():
							continue
						name = (Path("media") / path.relative_to(media_root)).as_posix()
						try:
							data = path.read_bytes()  # read first: a failed read must not leave half an entry
						except OSError:
							skipped.append(name)  # e.g. a cloud-only OneDrive file that cannot be downloaded now
							continue
						info = zipfile.ZipInfo(name, date_time=datetime.fromtimestamp(path.stat().st_mtime).timetuple()[:6])
						info.compress_type = zipfile.ZIP_DEFLATED
						archive.writestr(info, data)
				note = RESTORE_NOTE.format(when=f"{now:%d %B %Y at %H:%M}")
				if skipped:
					note += ("\nThese uploaded files could not be read when the backup was made, so they are NOT in it:\n"
							 + "".join(f"  {name}\n" for name in skipped))
				archive.writestr("RESTORE.txt", note)
			partial.replace(target)
		finally:
			partial.unlink(missing_ok=True)
	for old in list_backups()[BACKUPS_KEPT:]:
		(folder / old["name"]).unlink(missing_ok=True)
	return target, skipped


# ---------------------------------------------------------------------------
# Configuration checks
# ---------------------------------------------------------------------------

def _pending_migrations():
	executor = MigrationExecutor(connection)
	return executor.migration_plan(executor.loader.graph.leaf_nodes())


def configuration_checks():
	checks = []
	checks.append(Check(
		"Debug mode is off", not settings.DEBUG,
		"Off." if not settings.DEBUG else "On: error pages show code and settings to anyone who triggers an error.",
		"Set DEBUG = False in settings.py before the site goes live.",
	))
	insecure_key = str(settings.SECRET_KEY).startswith("django-insecure-")
	checks.append(Check(
		"Secret key is private", not insecure_key,
		"A custom key is set." if not insecure_key else "Still the development key Django generated.",
		"Generate a new key and load it from an environment variable.",
	))
	checks.append(Check(
		"Allowed hosts are set", bool(settings.ALLOWED_HOSTS),
		", ".join(settings.ALLOWED_HOSTS) if settings.ALLOWED_HOSTS else "Empty: only works on this computer with debug on.",
		"Add the site's domain name to ALLOWED_HOSTS.",
	))
	backend = settings.EMAIL_BACKEND.rsplit(".", 2)[-2] if "." in settings.EMAIL_BACKEND else settings.EMAIL_BACKEND
	sends_mail = backend == "smtp" and bool(getattr(settings, "EMAIL_HOST_USER", ""))
	checks.append(Check(
		"Emails are sent", sends_mail,
		f"Through {settings.EMAIL_HOST}." if sends_mail else f"Email backend is '{backend}': messages are not delivered.",
		"Configure SMTP so members and pastors receive their notices.",
	))
	password = getattr(settings, "EMAIL_HOST_PASSWORD", "")
	password_in_file = bool(password) and os.environ.get("EMAIL_HOST_PASSWORD") != password
	checks.append(Check(
		"Email password kept out of the code", not password_in_file,
		"Loaded from the environment." if not password_in_file else "Written in settings.py, so anyone with the code has it.",
		"Move it to an environment variable and change the app password.",
	))
	pending = _pending_migrations()
	checks.append(Check(
		"Database is up to date", not pending,
		"All changes applied." if not pending else f"{len(pending)} database change(s) not applied.",
		"Run: python manage.py migrate",
	))
	superusers = User.objects.filter(is_superuser=True, is_active=True).count()
	checks.append(Check(
		"More than one system administrator", superusers >= 2,
		f"{superusers} active superuser(s).",
		"Create a second superuser so the system is not locked if one person is unavailable.",
	))
	backups = list_backups()
	fresh = bool(backups) and backups[0]["when"] >= timezone.now() - timedelta(days=BACKUP_MAX_AGE_DAYS)
	checks.append(Check(
		"Recent database backup", fresh,
		f"Last backup {timezone.localtime(backups[0]['when']):%d %b %Y %H:%M}." if backups else "No backup has been made.",
		f"Click 'Back up now' at least every {BACKUP_MAX_AGE_DAYS} days and copy the file off this computer.",
	))
	return checks


# ---------------------------------------------------------------------------
# Accounts and sign-ins
# ---------------------------------------------------------------------------

def account_stats():
	active = User.objects.filter(is_active=True)
	day_ago = timezone.now() - timedelta(hours=24)
	today_start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
	return {
		"active_accounts": active.count(),
		"inactive_accounts": User.objects.filter(is_active=False).count(),
		"superusers": active.filter(is_superuser=True).count(),
		"staff": active.filter(is_staff=True, is_superuser=False).count(),
		"pastors": active.filter(officiant_profile__isnull=False).count(),
		"members": active.filter(member_account__isnull=False).count(),
		"logins_today": LoginEvent.objects.filter(succeeded=True, created_at__gte=today_start).count(),
		"failed_24h": LoginEvent.objects.filter(succeeded=False, created_at__gte=day_ago).count(),
	}


def attention_items():
	"""Accounts the administrator should look at, most serious first."""
	from django.urls import reverse

	now = timezone.now()
	items = []
	repeated = (
		LoginEvent.objects.filter(succeeded=False, created_at__gte=now - timedelta(hours=24))
		.values("username").annotate(n=Count("id"), last=Max("created_at")).filter(n__gte=FAILED_LOGIN_ALERT)
		.order_by("-n")
	)
	for row in repeated:
		user = User.objects.filter(username__iexact=row["username"]).first()
		target = f"account '{user.username}'" if user else f"unknown username '{row['username']}'"
		items.append({
			"level": "danger",
			"text": f"{row['n']} failed sign-ins in 24 hours for {target}.",
			"hint": "Possible password guessing. Check with the person; deactivate the account if needed." if user
			else "Someone is trying usernames that do not exist.",
			"url": reverse("admin_user_edit", args=[user.id]) if user else reverse("system_login_history") + "?result=failed",
			"action": "Review",
		})
	stale_before = now - timedelta(days=STALE_ADMIN_DAYS)
	for user in User.objects.filter(is_active=True, is_staff=True).exclude(last_login__gte=stale_before).order_by("username"):
		if user.date_joined >= stale_before:
			continue
		when = f"last signed in {timezone.localtime(user.last_login):%d %b %Y}" if user.last_login else "never signed in"
		items.append({
			"level": "warning",
			"text": f"{'Superuser' if user.is_superuser else 'Staff'} '{user.username}' has {when}.",
			"hint": f"Admin rights unused for {STALE_ADMIN_DAYS}+ days. Deactivate the account if they no longer serve.",
			"url": reverse("admin_user_edit", args=[user.id]), "action": "Manage",
		})
	for user in User.objects.filter(is_active=True, is_staff=True, email="").order_by("username"):
		items.append({
			"level": "warning",
			"text": f"{'Superuser' if user.is_superuser else 'Staff'} '{user.username}' has no email address.",
			"hint": "Admins need an email so they can be reached and recover access.",
			"url": reverse("admin_user_edit", args=[user.id]), "action": "Add email",
		})
	unused = User.objects.filter(
		is_active=True, last_login__isnull=True, is_staff=False, date_joined__lt=now - timedelta(days=UNUSED_ACCOUNT_DAYS),
	).count()
	if unused:
		items.append({
			"level": "info",
			"text": f"{unused} member or pastor account(s) created over {UNUSED_ACCOUNT_DAYS} days ago have never been used.",
			"hint": "They may not have received their login details.",
			"url": reverse("admin_user_list") + "?status=active", "action": "Open accounts",
		})
	no_login = Officiant.objects.filter(is_active=True, user__isnull=True).count()
	if no_login:
		items.append({
			"level": "info",
			"text": f"{no_login} active officiant(s) have no pastor login.",
			"hint": "Without one they cannot see their schedule or run counselling.",
			"url": reverse("admin_user_create") + "?type=pastor", "action": "Create login",
		})
	return items


def admin_accounts():
	return User.objects.filter(is_staff=True).order_by("-is_superuser", "-is_active", "username")


# ---------------------------------------------------------------------------
# Storage and data
# ---------------------------------------------------------------------------

def _folder_size(path):
	total = 0
	for root, _dirs, files in os.walk(path):
		for name in files:
			try:
				total += os.path.getsize(os.path.join(root, name))
			except OSError:
				pass
	return total


def storage_stats():
	db_path = Path(settings.DATABASES["default"]["NAME"])
	return {
		"database_size": db_path.stat().st_size if db_path.exists() else 0,
		"media_size": _folder_size(settings.MEDIA_ROOT) if Path(settings.MEDIA_ROOT).exists() else 0,
		"backups": list_backups(),
		"deleted_30d": DeletedRecord.objects.filter(created_at__gte=timezone.now() - timedelta(days=30)).count(),
		"member_accounts": MemberAccount.objects.count(),
	}


def recent_admin_activity(limit=10):
	"""Account and system changes (not church work): logins are in LoginEvent, church work on the church dashboard."""
	return (
		ActivityLog.objects.select_related("actor")
		.filter(Q(category=ActivityLog.CAT_AUTH) | Q(action="delete"))
		.exclude(action="login")
		.order_by("-created_at")[:limit]
	)
