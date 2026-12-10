"""
Pastor portal: a pastor (an Officiant with a login) sees their schedule, marks the dates they are
away, declines assignments, marks baptism preparation done and runs pre-marital counselling.
Approving, scheduling, completing and certificates stay with church staff.
"""
import calendar
from datetime import datetime, timedelta

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from . import notifications
from ._log import log, notify_member
from .decorators import pastor_required
from .models import (
	ActivityLog, BabyDedication, Baptism, BaptismStatusHistory, CounsellingSession, DedicationStatusHistory,
	MemberNotification, OfficiantUnavailability, SacramentStatus, Wedding, WeddingStatusHistory,
)
from .services.officiants import assignments_for, check_officiant

DECLINABLE = {
	"baptism": (Baptism, BaptismStatusHistory, {SacramentStatus.SCHEDULED}),
	"dedication": (BabyDedication, DedicationStatusHistory, {SacramentStatus.SCHEDULED}),
	"wedding": (Wedding, WeddingStatusHistory, {SacramentStatus.APPROVED, SacramentStatus.SCHEDULED}),
}
OPEN_WEDDING = {SacramentStatus.APPROVED, SacramentStatus.SCHEDULED}
REVIEW_URL_NAMES = {"baptism": "admin_baptism_review", "dedication": "admin_dedication_review", "wedding": "admin_wedding_review"}


def _my_candidates(officiant):
	"""Pending baptism candidates the church office asked this pastor to prepare."""
	return Baptism.objects.filter(
		status=SacramentStatus.PENDING, preparation_completed=False, preparation_pastor=officiant,
	)


def _parse_date(value):
	try:
		return datetime.strptime(value, "%Y-%m-%d").date()
	except (TypeError, ValueError):
		return None


def _parse_time(value):
	if not value:
		return None
	try:
		return datetime.strptime(value, "%H:%M").time()
	except ValueError:
		return None


# ---------------------------------------------------------------------------
# Dashboard, schedule and day sheet
# ---------------------------------------------------------------------------

def _counselling_alerts(officiant, today):
	"""Weddings within 30 days whose counselling this pastor has not signed off yet."""
	alerts = []
	weddings = Wedding.objects.filter(
		counselling_pastor=officiant, status__in=OPEN_WEDDING, counselling_completed=False,
		wedding_date__isnull=False, wedding_date__lte=today + timedelta(days=30),
	).select_related("groom", "bride")
	for w in weddings:
		alerts.append({
			"text": f"Wedding of {w.groom} & {w.bride} on {w.wedding_date:%d %b}: counselling not signed off yet.",
			"url": reverse("pastor_counselling_couple", args=[w.id]),
		})
	return alerts


@login_required
@pastor_required
def pastor_dashboard(request):
	officiant = request.officiant
	today = timezone.localdate()
	week = assignments_for(officiant, today, today + timedelta(days=7))
	month = assignments_for(officiant, today, today + timedelta(days=30))
	counts = {}
	for item in month:
		counts[item.kind_label] = counts.get(item.kind_label, 0) + 1
	return render(request, "pastor/dashboard.html", {
		"officiant": officiant,
		"today_items": [i for i in week if i.date == today],
		"week_items": [i for i in week if i.date != today],
		"month_counts": counts,
		"alerts": _counselling_alerts(officiant, today),
		"next_away": officiant.unavailability.filter(end_date__gte=today).first(),
		"pending_preparation": _my_candidates(officiant).count(),
	})


@login_required
@pastor_required
def pastor_schedule(request):
	officiant = request.officiant
	today = timezone.localdate()
	try:
		year = int(request.GET.get("year", today.year))
		month = int(request.GET.get("month", today.month))
		first = today.replace(year=year, month=month, day=1)
	except ValueError:
		year, month, first = today.year, today.month, today.replace(day=1)
	last = first.replace(day=calendar.monthrange(year, month)[1])
	items = assignments_for(officiant, first, last)
	away = list(officiant.unavailability.filter(start_date__lte=last, end_date__gte=first))
	events = [{"day": i.date.day, "label": f"{i.time_label if i.time else ''} {i.kind_label}".strip(), "type": i.kind,
			   "date": i.date} for i in items]
	away_days = {d for a in away for d in range(1, last.day + 1) if a.covers(first.replace(day=d))}
	upcoming = assignments_for(officiant, today, today + timedelta(days=90))
	prev_month = (first - timedelta(days=1)).replace(day=1)
	next_month = last + timedelta(days=1)
	return render(request, "pastor/schedule.html", {
		"officiant": officiant,
		"year": year, "month": month, "month_name": calendar.month_name[month],
		"month_rows": calendar.Calendar(firstweekday=0).monthdayscalendar(year, month),
		"events": events, "away_days": away_days, "month_items": items, "upcoming": upcoming,
		"prev": prev_month, "next": next_month, "today": today,
	})


@login_required
@pastor_required
def pastor_day_sheet(request, day):
	day_value = _parse_date(day)
	if day_value is None:
		raise Http404
	return render(request, "pastor/day_sheet.html", {
		"officiant": request.officiant,
		"day": day_value,
		"items": assignments_for(request.officiant, day_value, day_value),
	})


# ---------------------------------------------------------------------------
# Declining an assignment
# ---------------------------------------------------------------------------

@login_required
@pastor_required
def pastor_decline(request, kind, pk):
	if request.method != "POST" or kind not in DECLINABLE:
		raise Http404
	model, history_model, open_statuses = DECLINABLE[kind]
	record = get_object_or_404(model, id=pk, officiant_obj=request.officiant)
	if record.status not in open_statuses:
		messages.error(request, "This service can no longer be declined.")
		return redirect("pastor_schedule")
	reason = request.POST.get("reason", "").strip()
	if len(reason) < 3:
		messages.error(request, "Give the reason you cannot officiate, so the church can plan.")
		return redirect("pastor_schedule")
	record.officiant_obj = None
	record.officiant = ""
	record.save(update_fields=["officiant_obj", "officiant", "updated_at"])
	history_model.record(record, request.user, "officiant_declined", record.status, f"{request.officiant}: {reason}")
	log(request.user, "decline", ActivityLog.CAT_SYSTEM,
		f"{request.officiant} declined {record}. Reason: {reason}. A new officiant is needed.")
	notifications.notify_admin_officiant_declined(
		request.officiant, kind, record, reason,
		request.build_absolute_uri(reverse(REVIEW_URL_NAMES[kind], args=[record.id])),
	)
	messages.success(request, "You have declined this service. The church office has been told to find another officiant.")
	return redirect("pastor_schedule")


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------

@login_required
@pastor_required
def pastor_availability(request):
	officiant = request.officiant
	today = timezone.localdate()
	affected = []
	if request.method == "POST":
		start = _parse_date(request.POST.get("start_date"))
		end = _parse_date(request.POST.get("end_date")) or start
		reason = request.POST.get("reason", "").strip()[:200]
		if start is None:
			messages.error(request, "Choose the first day you are unavailable.")
			return redirect("pastor_availability")
		if end < start:
			messages.error(request, "The last day cannot be before the first day.")
			return redirect("pastor_availability")
		if end < today:
			messages.error(request, "That period is already in the past.")
			return redirect("pastor_availability")
		OfficiantUnavailability.objects.create(officiant=officiant, start_date=start, end_date=end, reason=reason)
		log(request.user, "update", ActivityLog.CAT_SYSTEM,
			f"{officiant} is unavailable {start:%d %b %Y} to {end:%d %b %Y}{': ' + reason if reason else ''}.")
		affected = [
			i for i in assignments_for(officiant, start, end)
			if i.can_decline or (i.kind == "counselling" and i.status == CounsellingSession.SCHEDULED)
		]
		if not affected:
			messages.success(request, "Saved. Staff cannot book you on these dates.")
			return redirect("pastor_availability")
		messages.warning(request, "Saved, but you already have services in this period. Decline them (or move the "
						 "counselling sessions) so the church can plan.")
	periods = officiant.unavailability.filter(end_date__gte=today)
	return render(request, "pastor/availability.html", {
		"officiant": officiant, "periods": periods, "affected": affected,
		"past_periods": officiant.unavailability.filter(end_date__lt=today).order_by("-start_date")[:10],
	})


@login_required
@pastor_required
def pastor_availability_delete(request, period_id):
	if request.method != "POST":
		raise Http404
	period = get_object_or_404(OfficiantUnavailability, id=period_id, officiant=request.officiant)
	period.delete()
	messages.success(request, "Removed. You can be booked on those dates again.")
	return redirect("pastor_availability")


# ---------------------------------------------------------------------------
# Pastoral tasks: baptism preparation
# ---------------------------------------------------------------------------

@login_required
@pastor_required
def pastor_tasks(request):
	if request.method == "POST":
		try:
			baptism = _my_candidates(request.officiant).get(id=request.POST.get("baptism_id"))
		except (Baptism.DoesNotExist, ValueError, ValidationError):
			raise Http404
		if not baptism.preparation_completed:
			baptism.preparation_completed = True
			baptism.save(update_fields=["preparation_completed", "updated_at"])
			BaptismStatusHistory.record(baptism, request.user, "preparation_done", baptism.status,
										f"Preparation confirmed by {request.officiant}.")
			log(request.user, "update", ActivityLog.CAT_BAPTISM,
				f"{request.officiant} confirmed baptism preparation for {baptism.person}. Ready for approval.")
			messages.success(request, f"Preparation recorded for {baptism.person}. Staff can now approve the request.")
		return redirect("pastor_tasks")
	return render(request, "pastor/tasks.html", {
		"officiant": request.officiant,
		"baptisms": _my_candidates(request.officiant).select_related("person").order_by("request_date"),
	})


# ---------------------------------------------------------------------------
# Pre-marital counselling
# ---------------------------------------------------------------------------

@login_required
@pastor_required
def pastor_counselling(request):
	officiant = request.officiant
	weddings = (
		Wedding.objects.filter(counselling_pastor=officiant, status__in=OPEN_WEDDING)
		.select_related("groom", "bride").order_by("wedding_date")
	)
	rows = []
	for w in weddings:
		sessions = list(w.counselling_sessions.all())
		rows.append({
			"wedding": w,
			"held": sum(1 for s in sessions if s.status == CounsellingSession.HELD),
			"next": next((s for s in sessions if s.status == CounsellingSession.SCHEDULED
						  and s.date >= timezone.localdate()), None),
		})
	return render(request, "pastor/counselling.html", {"officiant": officiant, "rows": rows})


def _session_message(session, verb):
	when = session.date.strftime("%A %d %B %Y") + (f" at {session.time:%H:%M}" if session.time else "")
	where = f" ({session.location})" if session.location else ""
	return f"Pre-marital counselling session {verb}: {when}{where} with {session.officiant}."


def _tell_couple(session, verb):
	message = _session_message(session, verb)
	for person in (session.wedding.groom, session.wedding.bride):
		notify_member(person, MemberNotification.CAT_WEDDING, message)
	notifications.send_counselling_update(session, message)


@login_required
@pastor_required
def pastor_counselling_couple(request, wedding_id):
	officiant = request.officiant
	wedding = get_object_or_404(Wedding.objects.select_related("groom", "bride"), id=wedding_id)
	if wedding.counselling_pastor_id != officiant.id:
		raise Http404
	here = redirect("pastor_counselling_couple", wedding_id=wedding.id)
	is_open = wedding.status in OPEN_WEDDING

	if request.method == "POST":
		action = request.POST.get("action", "")
		session = None
		if request.POST.get("session_id"):
			session = get_object_or_404(CounsellingSession, id=request.POST["session_id"], wedding=wedding)
		if not is_open:
			# Once the wedding is married or cancelled, its counselling record is final.
			messages.error(request, "This wedding is no longer open, so its counselling record cannot be changed.")
			return here

		if action in ("book", "reschedule"):
			day = _parse_date(request.POST.get("date"))
			time = _parse_time(request.POST.get("time"))
			if day is None:
				messages.error(request, "Choose the session date.")
				return here
			if day < timezone.localdate():
				messages.error(request, "A session cannot be booked in the past.")
				return here
			if wedding.wedding_date and day > wedding.wedding_date:
				messages.error(request, "Counselling sessions must be before the wedding date.")
				return here
			blockers, warnings = check_officiant(officiant, day, time, exclude=session)
			if blockers:
				for b in blockers:
					messages.error(request, b)
				return here
			for w in warnings:
				messages.warning(request, w)
			if action == "book":
				session = CounsellingSession(wedding=wedding, officiant=officiant)
			elif session.status != CounsellingSession.SCHEDULED:
				messages.error(request, "Only a booked session can be moved.")
				return here
			session.date, session.time = day, time
			session.location = request.POST.get("location", "").strip()[:200]
			session.topic = request.POST.get("topic", "").strip()[:200]
			session.save()
			verb = "booked" if action == "book" else "moved"
			WeddingStatusHistory.record(wedding, request.user, f"counselling_{verb}", wedding.status,
										f"{day:%d %b %Y}{f' {time:%H:%M}' if time else ''}")
			_tell_couple(session, verb)
			messages.success(request, f"Session {verb}. The couple has been notified.")
			return here

		if action == "cancel_session":
			if session is None or session.status != CounsellingSession.SCHEDULED:
				messages.error(request, "Only a booked session can be cancelled.")
				return here
			session.status = CounsellingSession.CANCELLED
			session.save(update_fields=["status", "updated_at"])
			WeddingStatusHistory.record(wedding, request.user, "counselling_cancelled", wedding.status, f"{session.date:%d %b %Y}")
			_tell_couple(session, "cancelled")
			messages.success(request, "Session cancelled. The couple has been notified.")
			return here

		if action == "record":
			if session is None or session.status == CounsellingSession.CANCELLED:
				messages.error(request, "Choose a booked session to record.")
				return here
			if session.date > timezone.localdate():
				messages.error(request, "You can record a session on or after its date.")
				return here
			outcome = request.POST.get("outcome")
			if outcome not in (CounsellingSession.HELD, CounsellingSession.MISSED):
				messages.error(request, "Say whether the session was held or missed.")
				return here
			session.status = outcome
			session.groom_attended = outcome == CounsellingSession.HELD and request.POST.get("groom_attended") == "on"
			session.bride_attended = outcome == CounsellingSession.HELD and request.POST.get("bride_attended") == "on"
			session.notes = request.POST.get("notes", "").strip()
			session.save()
			messages.success(request, "Session recorded.")
			return here

		if action == "sign_off":
			if wedding.counselling_completed:
				messages.info(request, "Counselling is already signed off.")
				return here
			if not wedding.counselling_sessions.filter(
				status=CounsellingSession.HELD, groom_attended=True, bride_attended=True,
			).exists():
				messages.error(request, "Record at least one held session that both partners attended before signing off.")
				return here
			wedding.counselling_completed = True
			wedding.save(update_fields=["counselling_completed", "updated_at"])
			WeddingStatusHistory.record(wedding, request.user, "counselling_signed_off", wedding.status, f"Signed off by {officiant}.")
			log(request.user, "update", ActivityLog.CAT_WEDDING, f"{officiant} signed off counselling for {wedding.groom} & {wedding.bride}.")
			for person in (wedding.groom, wedding.bride):
				notify_member(person, MemberNotification.CAT_WEDDING, "Your pre-marital counselling is complete.")
			messages.success(request, "Counselling signed off. The church can now record the marriage once the other steps are done.")
			return here

		if action == "withdraw_sign_off":
			if not wedding.counselling_completed:
				return here
			wedding.counselling_completed = False
			wedding.save(update_fields=["counselling_completed", "updated_at"])
			WeddingStatusHistory.record(wedding, request.user, "counselling_sign_off_withdrawn", wedding.status,
										request.POST.get("reason", "").strip())
			log(request.user, "update", ActivityLog.CAT_WEDDING, f"{officiant} withdrew the counselling sign-off for {wedding.groom} & {wedding.bride}.")
			messages.success(request, "Sign-off withdrawn.")
			return here

		messages.error(request, "Invalid action.")
		return here

	sessions = wedding.counselling_sessions.select_related("officiant")
	return render(request, "pastor/counselling_couple.html", {
		"officiant": officiant,
		"wedding": wedding,
		"sessions": sessions,
		"is_open": is_open,
		"today": timezone.localdate(),
		"can_sign_off": sessions.filter(status=CounsellingSession.HELD, groom_attended=True, bride_attended=True).exists(),
	})


# ---------------------------------------------------------------------------
# Notifications and own account
# ---------------------------------------------------------------------------

@login_required
@pastor_required
def pastor_notifications(request):
	qs = MemberNotification.objects.filter(user=request.user)
	page_obj = Paginator(qs, 20).get_page(request.GET.get("page"))
	qs.filter(is_read=False).update(is_read=True)
	return render(request, "member/notifications.html", {"page_obj": page_obj})


@login_required
@pastor_required
def pastor_mark_notifications_read(request):
	if request.method == "POST":
		MemberNotification.objects.filter(user=request.user, is_read=False).update(is_read=True)
	return redirect("pastor_notifications")


@login_required
@pastor_required
def pastor_account(request):
	"""The pastor's own profile: names and title, contact details, photo, login details and password."""
	from .views import (
		_apply_officiant_values, _login_identity_error, _officiant_form_error, _officiant_form_values,
	)

	officiant = request.officiant
	user = request.user
	here = redirect("pastor_account")
	if request.method == "POST":
		action = request.POST.get("action", "")

		if action == "password":
			current = request.POST.get("current_password", "")
			new = request.POST.get("new_password", "")
			confirm = request.POST.get("confirm_password", "")
			if not user.check_password(current):
				messages.error(request, "Your current password is not correct.")
				return here
			if new != confirm:
				messages.error(request, "The new passwords do not match.")
				return here
			if user.check_password(new):
				messages.error(request, "The new password must be different from the current one.")
				return here
			try:
				validate_password(new, user)
			except ValidationError as exc:
				messages.error(request, " ".join(exc.messages))
				return here
			user.set_password(new)
			user.save(update_fields=["password"])
			update_session_auth_hash(request, user)
			messages.success(request, "Password changed.")
			return here

		if action == "account":
			username = request.POST.get("username", "").strip()
			email = request.POST.get("email", "").strip()
			if not username:
				messages.error(request, "Username is required.")
				return here
			error = _login_identity_error(username, email, exclude_user=user, email_required=True)
			if error:
				messages.error(request, error)
				return here
			user.username, user.email = username, email
			user.save(update_fields=["username", "email"])
			messages.success(request, "Account details updated.")
			return here

		if action == "personal":
			values = _officiant_form_values(request)
			values["phone"] = officiant.phone  # edited with contact details
			error = _officiant_form_error(values, officiant=officiant)
			if error:
				messages.error(request, error)
				return here
			_apply_officiant_values(officiant, values)
			officiant.save()
			messages.success(request, "Personal details updated. Certificates will show your name as "
							 f"\"{officiant}\".")
			return here

		if action == "contact":
			from .views import _validate_phone

			phone = request.POST.get("phone", "").strip()
			address = request.POST.get("address", "").strip()
			photo = request.FILES.get("profile_photo")
			error = _validate_phone(phone)
			if not error and photo:
				if not getattr(photo, "content_type", "").startswith("image/"):
					error = "Profile picture must be an image file."
				elif photo.size > 5 * 1024 * 1024:
					error = "Profile picture must be 5MB or smaller."
			if error:
				messages.error(request, error)
				return here
			officiant.phone, officiant.address = phone, address
			if request.POST.get("remove_photo") == "on" and officiant.profile_photo:
				officiant.profile_photo.delete(save=False)
				officiant.profile_photo = ""
			if photo:
				if officiant.profile_photo:
					officiant.profile_photo.delete(save=False)
				officiant.profile_photo = photo
			officiant.save()
			messages.success(request, "Contact details updated.")
			return here

		messages.error(request, "Invalid action.")
		return here

	from .models import OFFICIANT_TITLES, Officiant

	return render(request, "pastor/account.html", {
		"officiant": officiant,
		"has_member_account": hasattr(user, "member_account"),
		"title_choices": OFFICIANT_TITLES,
		"gender_choices": Officiant.GENDER_CHOICES,
	})
