"""Sign-in protection: login lockout, one-time sign-up codes and password strength."""
import secrets
from datetime import datetime, timedelta

from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.utils import timezone

# Login lockout: too many wrong passwords in a short time blocks further tries for a while.
LOCKOUT_WINDOW = timedelta(minutes=15)
MAX_FAILED_PER_USERNAME = 5
MAX_FAILED_PER_IP = 20


def client_ip(request):
	return request.META.get("REMOTE_ADDR") or None


def login_lockout_minutes(username, ip):
	"""Minutes left before this username (or this computer) may try again; 0 when not locked."""
	from base.models import LoginEvent

	since = timezone.now() - LOCKOUT_WINDOW
	failures = LoginEvent.objects.filter(succeeded=False, created_at__gte=since)
	blocking = None
	if username:
		user_events = LoginEvent.objects.filter(username__iexact=username, created_at__gte=since)
		last_success = user_events.filter(succeeded=True).order_by("-created_at").first()
		user_failures = failures.filter(username__iexact=username)
		if last_success is not None:
			user_failures = user_failures.filter(created_at__gt=last_success.created_at)
		if user_failures.count() >= MAX_FAILED_PER_USERNAME:
			blocking = user_failures.order_by("-created_at")[MAX_FAILED_PER_USERNAME - 1]
	if blocking is None and ip:
		ip_failures = failures.filter(ip_address=ip)
		if ip_failures.count() >= MAX_FAILED_PER_IP:
			blocking = ip_failures.order_by("-created_at")[MAX_FAILED_PER_IP - 1]
	if blocking is None:
		return 0
	unlocks = blocking.created_at + LOCKOUT_WINDOW
	seconds = (unlocks - timezone.now()).total_seconds()
	return max(1, int(seconds // 60) + (1 if seconds % 60 else 0))


def password_problems(password, user=None):
	"""The system's password rules (settings.AUTH_PASSWORD_VALIDATORS) as a list of messages."""
	try:
		validate_password(password, user=user)
	except ValidationError as error:
		return list(error.messages)
	return []


# One-time sign-up codes, kept in the visitor's session.
SIGNUP_SESSION_KEY = "member_signup"
CODE_LIFETIME = timedelta(minutes=10)
VERIFIED_LIFETIME = timedelta(minutes=30)
MAX_CODE_ATTEMPTS = 5
MAX_CODES_PER_PERSON = 3
CODES_WINDOW_SECONDS = 30 * 60


def mask_email(email):
	local, _, domain = (email or "").partition("@")
	if not domain:
		return ""
	shown = local[:2] if len(local) > 2 else local[:1]
	return f"{shown}{'*' * max(3, len(local) - len(shown))}@{domain}"


def codes_sent_recently(person_id):
	return cache.get(f"signup-codes:{person_id}", 0)


def start_signup(session, person):
	"""Create a new 6-digit code for `person`, remember it (hashed) in the session and return it."""
	key = f"signup-codes:{person.id}"
	cache.set(key, cache.get(key, 0) + 1, CODES_WINDOW_SECONDS)
	code = f"{secrets.randbelow(1_000_000):06d}"
	session[SIGNUP_SESSION_KEY] = {
		"person_id": str(person.id),
		"code_hash": make_password(code),
		"expires": (timezone.now() + CODE_LIFETIME).isoformat(),
		"attempts": 0,
		"verified_until": "",
	}
	session.modified = True
	return code


def cancel_signup(session, person_id):
	"""The code could not be sent: forget it, and do not count it against the person's limit."""
	key = f"signup-codes:{person_id}"
	sent = cache.get(key, 0)
	if sent > 0:
		cache.set(key, sent - 1, CODES_WINDOW_SECONDS)
	end_signup(session)


def check_signup_code(session, code):
	"""Return (person_id, error). On success the session is marked verified for VERIFIED_LIFETIME."""
	data = session.get(SIGNUP_SESSION_KEY)
	if not data:
		return None, "Find your member record first so we can send you a code."
	if data["attempts"] >= MAX_CODE_ATTEMPTS:
		return None, "Too many wrong codes. Ask for a new code."
	if timezone.now() > datetime.fromisoformat(data["expires"]):
		return None, "This code has expired. Ask for a new code."
	code = (code or "").strip().replace(" ", "")
	if not code.isdigit() or len(code) != 6 or not check_password(code, data["code_hash"]):
		data["attempts"] += 1
		session.modified = True
		left = MAX_CODE_ATTEMPTS - data["attempts"]
		if left <= 0:
			return None, "Too many wrong codes. Ask for a new code."
		return None, f"That code is not correct. {left} attempt{'s' if left != 1 else ''} left."
	data["verified_until"] = (timezone.now() + VERIFIED_LIFETIME).isoformat()
	data["code_hash"] = ""
	session.modified = True
	return data["person_id"], None


def verified_signup_person_id(session):
	"""The member record this visitor has proved they own, or None."""
	data = session.get(SIGNUP_SESSION_KEY) or {}
	until = data.get("verified_until")
	if not until or timezone.now() > datetime.fromisoformat(until):
		return None
	return data.get("person_id")


def end_signup(session):
	session.pop(SIGNUP_SESSION_KEY, None)
