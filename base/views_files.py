"""Uploaded files (/media/...) are served only to the people allowed to see them.

Health documents and civil marriage certificates are sensitive personal data, so only church
staff can open them. A certificate PDF can be opened by staff and by the members it was issued
to. Profile and couple photos need a signed-in user. Everything else is refused.
"""
from pathlib import PurePosixPath

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.http import Http404
from django.views.static import serve

from base.models import Officiant

STAFF_ONLY = {"wedding_health_documents", "civil_marriage_certificates"}
SIGNED_IN = {"member_profiles", "admin_profiles", "officiant_profiles", "wedding_photos"}
CERTIFICATE_FILES = {"certificates", "qr_codes"}


def _member_person(user):
	account = getattr(user, "member_account", None)
	return account.person if account is not None else None


def _can_open_certificate(user, name, folder):
	field = "certificate_file" if folder == "certificates" else "qr_code_image"
	person = _member_person(user)
	if person is None:
		return False
	from base.views import _member_certificates

	return _member_certificates(person).filter(**{field: name}).exists()


def can_open(user, name):
	"""True if `user` may open the uploaded file stored as `name` (e.g. "certificates/x.pdf")."""
	if not user.is_authenticated or not user.is_active:
		return False
	folder = PurePosixPath(name).parts[0] if name else ""
	if user.is_staff:
		return True
	if folder in SIGNED_IN:
		return True
	if folder == "officiant_signatures":
		return Officiant.objects.filter(user=user, signature_image=name).exists()
	if folder in CERTIFICATE_FILES:
		return _can_open_certificate(user, name, folder)
	return False


def protected_media(request, path):
	name = PurePosixPath(path).as_posix()
	if ".." in PurePosixPath(name).parts:
		raise Http404
	if not request.user.is_authenticated:
		return redirect_to_login(request.get_full_path())
	if not can_open(request.user, name):
		raise Http404
	response = serve(request, name, document_root=settings.MEDIA_ROOT)
	response["Cache-Control"] = "private, no-store"
	response["X-Content-Type-Options"] = "nosniff"
	return response
