"""Data protection (Rwanda Law No 058/2021): the privacy notice and the member's own data rights.

- Anyone can read the privacy notice.
- A member agrees to it when signing up, or later from the dashboard.
- A member can download a copy of the data the church holds about them.
- A member can ask the office to correct or delete their data; the request appears in the office notifications.
"""
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from base import notifications
from base._log import log
from base.decorators import member_required
from base.models import (
	ActivityLog, BabyDedication, Baptism, CounsellingSession, MemberNotification, Wedding, WeddingRequest,
)

PRIVACY_NOTICE_VERSION = "2026-12-12"

PERSON_FIELDS = [
	"first_name", "last_name", "gender", "date_of_birth", "nationality", "country", "province", "district",
	"sector", "cell", "village", "address", "phone", "email", "marital_status", "spouse_name", "occupation",
	"emergency_contact_name", "emergency_contact_phone", "is_member", "date_joined", "is_active",
]

DATA_REQUEST_KINDS = {
	"correct": "correct",
	"delete": "delete",
	"other": "ask about",
}


def privacy_notice(request):
	return render(request, "public/privacy.html", {"notice_version": PRIVACY_NOTICE_VERSION})


@login_required
@member_required
@require_POST
def member_privacy_accept(request):
	account = request.user.member_account
	if account.privacy_consent_at is None:
		account.privacy_consent_at = timezone.now()
		account.save(update_fields=["privacy_consent_at", "updated_at"])
		messages.success(request, "Thank you. Your agreement to the privacy notice has been recorded.")
	return redirect("member_dashboard")


def _value(value):
	if value is None:
		return ""
	if hasattr(value, "isoformat"):
		return value.isoformat()
	return value


def _person_data(person):
	if person is None:
		return None
	return {"name": f"{person.first_name} {person.last_name}".strip(),
			**{field: _value(getattr(person, field)) for field in PERSON_FIELDS}}


def _short_person(person):
	return f"{person.first_name} {person.last_name}".strip() if person else ""


def member_data_export(user):
	"""Everything the system holds about this member, as plain data."""
	from base.views import _member_certificates

	account = user.member_account
	person = account.person
	baptisms = Baptism.objects.filter(person=person)
	dedications = BabyDedication.objects.filter(
		Q(father=person) | Q(mother=person) | Q(requested_by=person) | Q(child=person)
	).select_related("child", "father", "mother")
	wedding_requests = WeddingRequest.objects.filter(Q(submitter=person) | Q(partner=person)).select_related("submitter", "partner")
	weddings = Wedding.objects.filter(Q(groom=person) | Q(bride=person)).select_related("groom", "bride")
	sessions = CounsellingSession.objects.filter(wedding__in=weddings).select_related("officiant")
	return {
		"exported_at": timezone.now().isoformat(),
		"about": "A copy of the personal data New Life Bible Church holds about you in its records system.",
		"account": {
			"username": user.username,
			"email": user.email,
			"date_created": _value(user.date_joined),
			"last_login": _value(user.last_login),
			"privacy_notice_agreed_at": _value(account.privacy_consent_at),
			"profile_photo": bool(account.profile_photo),
		},
		"person": _person_data(person),
		"baptisms": [{
			"status": b.status, "request_date": _value(b.request_date), "baptism_date": _value(b.baptism_date),
			"location": b.location, "officiant": b.officiant, "register_number": b.register_number,
			"witnesses": b.witnesses,
		} for b in baptisms],
		"child_dedications": [{
			"child": _short_person(d.child), "father": _short_person(d.father), "mother": _short_person(d.mother),
			"status": d.status, "request_date": _value(d.request_date), "dedication_date": _value(d.dedication_date),
			"register_number": d.register_number,
		} for d in dedications],
		"wedding_requests": [{
			"submitted_by": _short_person(r.submitter), "partner": _short_person(r.partner), "status": r.status,
			"partner_confirmed": r.partner_consented, "submitted_at": _value(r.created_at),
			"health_document_uploaded": bool(r.submitter_health_document if r.submitter_id == person.id else r.partner_health_document),
		} for r in wedding_requests],
		"weddings": [{
			"groom": _short_person(w.groom), "bride": _short_person(w.bride), "status": w.status,
			"wedding_date": _value(w.wedding_date), "civil_marriage_date": _value(w.civil_marriage_date),
			"register_number": w.register_number, "marriage_resolution": w.marriage_resolution,
		} for w in weddings],
		"counselling_sessions": [{
			"date": _value(c.date), "topic": c.topic, "status": c.status,
			"pastor": str(c.officiant) if c.officiant else "",
		} for c in sessions],
		"certificates": [{
			"certificate_number": c.certificate_number, "service": c.service_type, "issued_date": _value(c.issued_date),
			"valid": c.is_valid,
		} for c in _member_certificates(person)],
		"notifications": [{
			"date": _value(n.created_at), "message": n.message,
		} for n in MemberNotification.objects.filter(user=user)],
	}


@login_required
@member_required
def member_data_download(request):
	data = member_data_export(request.user)
	person = request.user.member_account.person
	log(request.user, "export", ActivityLog.CAT_MEMBER,
		f"{person.first_name} {person.last_name} downloaded a copy of their personal data.",
		audience=ActivityLog.AUDIENCE_LOG)
	response = HttpResponse(json.dumps(data, indent=2, ensure_ascii=False), content_type="application/json; charset=utf-8")
	response["Content-Disposition"] = f'attachment; filename="my-church-data-{timezone.localdate():%Y-%m-%d}.json"'
	response["Cache-Control"] = "private, no-store"
	return response


@login_required
@member_required
@require_POST
def member_data_request(request):
	kind = request.POST.get("kind", "")
	details = request.POST.get("details", "").strip()
	if kind not in DATA_REQUEST_KINDS:
		messages.error(request, "Choose what you would like the office to do with your data.")
		return redirect("member_profile")
	if not details:
		messages.error(request, "Tell the office what should change, so they can act on your request.")
		return redirect("member_profile")
	details = details[:1000]
	person = request.user.member_account.person
	name = f"{person.first_name} {person.last_name}".strip()
	log(request.user, "data_request", ActivityLog.CAT_MEMBER,
		f"Data protection request: {name} asked the office to {DATA_REQUEST_KINDS[kind]} their personal data. "
		f"Details: {details[:200]}{'...' if len(details) > 200 else ''}",
		audience=ActivityLog.AUDIENCE_OFFICE)
	notifications.notify_admin_data_request(name, DATA_REQUEST_KINDS[kind], details)
	MemberNotification.objects.create(
		user=request.user, category=MemberNotification.CAT_SYSTEM,
		message="Your data protection request was sent to the church office. They will contact you about it.",
	)
	messages.success(request, "Your request was sent to the church office. They will contact you about it.")
	return redirect("member_profile")
