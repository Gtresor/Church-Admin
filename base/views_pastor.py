"""
Pastor portal: a pastor (an Officiant with a login) sees their schedule, marks the dates they are
away, accepts or declines assignments and runs pre-marital counselling.
Approving, scheduling, completing and certificates stay with church staff.
"""
import calendar
from datetime import date, datetime, timedelta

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
from .models import age_on
from .services.officiants import assignments_for, check_officiant

DECLINABLE = {
	"baptism": (Baptism, BaptismStatusHistory, {SacramentStatus.SCHEDULED}),
	"dedication": (BabyDedication, DedicationStatusHistory, {SacramentStatus.SCHEDULED}),
	"wedding": (Wedding, WeddingStatusHistory, {SacramentStatus.APPROVED, SacramentStatus.SCHEDULED}),
}
OPEN_WEDDING = {SacramentStatus.APPROVED, SacramentStatus.SCHEDULED}
REVIEW_URL_NAMES = {"baptism": "admin_baptism_review", "dedication": "admin_dedication_review", "wedding": "admin_wedding_review"}
DATE_FIELDS = {"baptism": "baptism_date", "dedication": "dedication_date", "wedding": "wedding_date"}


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


def _reply_alerts(officiant, today):
	"""Upcoming services assigned to this pastor that they have not accepted or declined yet."""
	return [
		{"text": f"{item.title} on {item.date:%d %b}: please accept or decline.", "url": reverse("pastor_schedule")}
		for item in assignments_for(officiant, today, None, kinds={"baptism", "dedication", "wedding"})
		if item.awaiting_reply
	]


@login_required
@pastor_required
def pastor_dashboard(request):
	officiant = request.officiant
	today = timezone.localdate()
	ahead = assignments_for(officiant, today)  # everything from today on, however far ahead
	month_end = today + timedelta(days=30)
	counts = {}
	for item in ahead:
		if item.date <= month_end:
			counts[item.kind_label] = counts.get(item.kind_label, 0) + 1
	return render(request, "pastor/dashboard.html", {
		"officiant": officiant,
		"today_items": [i for i in ahead if i.date == today],
		"upcoming_items": [i for i in ahead if i.date > today],
		"month_counts": counts,
		"alerts": _reply_alerts(officiant, today) + _counselling_alerts(officiant, today),
		"to_confirm": [
			item for item in assignments_for(officiant, None, today, kinds={"baptism", "dedication", "wedding"})
			if item.can_mark_held
		],
		"next_away": officiant.unavailability.filter(end_date__gte=today).first(),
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
# Accepting or declining an assignment, and confirming it took place
# ---------------------------------------------------------------------------

@login_required
@pastor_required
def pastor_mark_held(request, kind, pk):
	"""The officiant confirms the service took place; the church office then records it in the register."""
	if request.method != "POST" or kind not in DECLINABLE:
		raise Http404
	model, history_model, _ = DECLINABLE[kind]
	record = get_object_or_404(model, id=pk, officiant_obj=request.officiant)
	day = getattr(record, DATE_FIELDS[kind])
	if record.status != SacramentStatus.SCHEDULED or day is None:
		messages.error(request, "Only a scheduled service can be confirmed.")
		return redirect("pastor_dashboard")
	if day > timezone.localdate():
		messages.error(request, "You can confirm a service only on or after its date.")
		return redirect("pastor_dashboard")
	if record.held_confirmed_at:
		messages.info(request, "You have already confirmed this service.")
		return redirect("pastor_dashboard")
	note = request.POST.get("note", "").strip()[:1000]
	now = timezone.now()
	record.held_confirmed_at = now
	record.held_note = note
	fields = ["held_confirmed_at", "held_note", "updated_at"]
	if not record.officiant_confirmed_at:
		record.officiant_confirmed_at = now  # serving it is accepting it
		fields.append("officiant_confirmed_at")
	record.save(update_fields=fields)
	history_model.record(record, request.user, "officiant_held", record.status,
						 f"{request.officiant} confirmed it took place." + (f" Note: {note}" if note else ""))
	log(request.user, "update", ActivityLog.CAT_SYSTEM, f"{request.officiant} confirmed {record} took place.")
	messages.success(request, "Thank you. The church office will now record it in the register.")
	return redirect("pastor_dashboard")


@login_required
@pastor_required
def pastor_accept(request, kind, pk):
	if request.method != "POST" or kind not in DECLINABLE:
		raise Http404
	model, history_model, open_statuses = DECLINABLE[kind]
	record = get_object_or_404(model, id=pk, officiant_obj=request.officiant)
	if record.status not in open_statuses:
		messages.error(request, "This service can no longer be accepted.")
		return redirect("pastor_schedule")
	if record.officiant_confirmed_at:
		messages.info(request, "You have already accepted this service.")
		return redirect("pastor_schedule")
	record.officiant_confirmed_at = timezone.now()
	record.save(update_fields=["officiant_confirmed_at", "updated_at"])
	history_model.record(record, request.user, "officiant_accepted", record.status, f"Accepted by {request.officiant}.")
	log(request.user, "accept", ActivityLog.CAT_SYSTEM, f"{request.officiant} accepted {record}.")
	messages.success(request, "Thank you. The church office can see you have accepted this service.")
	return redirect("pastor_schedule")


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
	day = getattr(record, DATE_FIELDS[kind])
	with transaction.atomic():
		record.officiant_obj = None
		record.officiant = ""
		record.save(update_fields=["officiant_obj", "officiant", "updated_at"])
		history_model.record(record, request.user, "officiant_declined", record.status, f"{request.officiant}: {reason}")
		# The pastor said they cannot serve that day, so mark them unavailable for it:
		# the church office cannot hand them another service on the same day by mistake.
		blocked_day = False
		if day and not OfficiantUnavailability.objects.filter(
			officiant=request.officiant, start_date__lte=day, end_date__gte=day,
		).exists():
			OfficiantUnavailability.objects.create(
				officiant=request.officiant, start_date=day, end_date=day,
				reason=reason[:200],
			)
			blocked_day = True
	log(request.user, "decline", ActivityLog.CAT_SYSTEM,
		f"{request.officiant} declined {record}. Reason: {reason}. A new officiant is needed.")
	notifications.notify_admin_officiant_declined(
		request.officiant, kind, record, reason,
		request.build_absolute_uri(reverse(REVIEW_URL_NAMES[kind], args=[record.id])),
	)
	messages.success(request, "You have declined this service. The church office has been told to find another officiant.")
	if blocked_day:
		messages.info(
			request,
			f"You are now marked unavailable on {day:%d %B %Y}. Remove it under Availability if you can serve after all.",
		)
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
# Pre-marital counselling
# ---------------------------------------------------------------------------

@login_required
@pastor_required
def pastor_counselling(request):
	"""Couples the pastor is counselling, and below them every couple whose counselling is finished."""
	officiant = request.officiant
	today = timezone.localdate()
	weddings = (
		Wedding.objects.filter(Q(counselling_pastor=officiant) | Q(counselling_sessions__officiant=officiant))
		.distinct().select_related("groom", "bride", "counselling_pastor").prefetch_related("counselling_sessions")
	)
	active, completed = [], []
	for w in weddings:
		sessions = list(w.counselling_sessions.all())
		mine = w.counselling_pastor_id == officiant.id
		is_open = w.status in OPEN_WEDDING
		if not is_open and not sessions and not w.counselling_completed:
			continue  # closed before any counselling took place: nothing to look back on
		held = [s for s in sessions if s.status == CounsellingSession.HELD]
		row = {
			"wedding": w,
			"held": len(held),
			"total": sum(1 for s in sessions if s.status != CounsellingSession.CANCELLED),
			"last": max((s.date for s in held), default=None),
			"next": next((s for s in sessions if s.status == CounsellingSession.SCHEDULED and s.date >= today), None),
			"couple": _couple_details(w),
		}
		if is_open and mine and not w.counselling_completed:
			active.append(row)
			continue
		if not mine:
			row["state"] = f"Handed over to {w.counselling_pastor}" if w.counselling_pastor_id else "Handed over"
		elif w.status == SacramentStatus.MARRIED:
			row["state"] = "Completed · married"
		elif w.status in (SacramentStatus.CANCELLED, SacramentStatus.REJECTED):
			row["state"] = "Closed · wedding " + ("cancelled" if w.status == SacramentStatus.CANCELLED else "declined")
		else:
			row["state"] = "Completed · wedding to come"
		row["done"] = w.counselling_completed
		completed.append(row)
	far = date.max
	active.sort(key=lambda r: r["wedding"].wedding_date or far)
	completed.sort(key=lambda r: r["last"] or r["wedding"].wedding_date or date.min, reverse=True)
	return render(request, "pastor/counselling.html", {
		"officiant": officiant, "rows": active, "completed_rows": completed,
	})


def _couple_details(wedding):
	"""Contact details and ages of the couple, for the counselling pastor's pop-up."""
	today = timezone.localdate()
	details = []
	for role, person, church in (("Groom", wedding.groom, wedding.groom_church_name),
								 ("Bride", wedding.bride, wedding.bride_church_name)):
		details.append({
			"role": role, "person": person, "age": age_on(person, today),
			"age_at_wedding": age_on(person, wedding.wedding_date) if wedding.wedding_date else None,
			"church": "Member of this church" if person.is_member else (church or "Not given"),
		})
	return details


def _my_counselling_wedding(officiant, wedding_id):
	"""A couple this pastor counsels now, or counselled before (then only to look back at the sessions)."""
	wedding = get_object_or_404(Wedding.objects.select_related("groom", "bride", "counselling_pastor"), id=wedding_id)
	if wedding.counselling_pastor_id != officiant.id and not wedding.counselling_sessions.filter(officiant=officiant).exists():
		raise Http404
	return wedding


def _counselling_read_only(officiant, wedding):
	"""Why this counselling record can no longer be changed by this pastor, or None if it can."""
	if wedding.counselling_pastor_id != officiant.id:
		return f"{wedding.counselling_pastor or 'Another pastor'} now counsels this couple. You can still read the sessions you held."
	if wedding.status == SacramentStatus.MARRIED:
		return "The marriage has been recorded, so this counselling record is final. You can still read every session."
	if wedding.status not in OPEN_WEDDING:
		return f"The wedding was {'cancelled' if wedding.status == SacramentStatus.CANCELLED else 'declined'}, so this counselling record is final."
	return None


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
	wedding = _my_counselling_wedding(officiant, wedding_id)
	here = redirect("pastor_counselling_couple", wedding_id=wedding.id)
	read_only = _counselling_read_only(officiant, wedding)
	is_open = read_only is None

	if request.method == "POST":
		action = request.POST.get("action", "")
		session = None
		if request.POST.get("session_id"):
			session = get_object_or_404(CounsellingSession, id=request.POST["session_id"], wedding=wedding)
		if not is_open:
			# Once the wedding is married or cancelled (or handed to another pastor), the record is final.
			messages.error(request, read_only)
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
			notifications.send_counselling_complete(wedding)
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
	if wedding.counselling_pastor_id != officiant.id:
		sessions = sessions.filter(officiant=officiant)  # handed over: only the sessions this pastor held
	return render(request, "pastor/counselling_couple.html", {
		"officiant": officiant,
		"wedding": wedding,
		"sessions": sessions,
		"is_open": is_open,
		"read_only": read_only,
		"today": timezone.localdate(),
		"can_sign_off": sessions.filter(status=CounsellingSession.HELD, groom_attended=True, bride_attended=True).exists(),
		"couple": _couple_details(wedding),
	})


@login_required
@pastor_required
def pastor_counselling_session(request, session_id):
	"""One counselling session: start it, take notes, record who came, then mark it done or missed."""
	officiant = request.officiant
	session = get_object_or_404(CounsellingSession.objects.select_related("wedding"), id=session_id)
	wedding = _my_counselling_wedding(officiant, session.wedding_id)
	if wedding.counselling_pastor_id != officiant.id and session.officiant_id != officiant.id:
		raise Http404  # a pastor who handed the couple over sees only the sessions they held
	here = redirect("pastor_counselling_session", session_id=session.id)
	today = timezone.localdate()
	read_only = _counselling_read_only(officiant, wedding)
	is_open = read_only is None
	# Like a class: the session is live once the pastor opens it, whatever time it was booked for.
	can_work = is_open and session.status != CounsellingSession.CANCELLED and (
		session.started_at is not None or session.status != CounsellingSession.SCHEDULED
	)

	if request.method == "POST":
		action = request.POST.get("action", "")
		if not is_open:
			messages.error(request, read_only)
			return here
		if session.status == CounsellingSession.CANCELLED:
			messages.error(request, "This session was cancelled.")
			return here
		if action == "start":
			if session.status == CounsellingSession.SCHEDULED and not session.started_at:
				# Opening only records when it started; the booked date and time stay as the pastor set them.
				session.started_at = timezone.now()
				session.save(update_fields=["started_at", "updated_at"])
				WeddingStatusHistory.record(wedding, request.user, "counselling_started", wedding.status,
											f"Opened {timezone.localtime(session.started_at):%d %b %Y %H:%M}")
				messages.success(request, "Session started. Take your notes below and mark it done at the end.")
			return here

		if session.status == CounsellingSession.SCHEDULED and not session.started_at:
			messages.error(request, "Open the session first.")
			return here

		if action in ("save", "done", "missed"):
			groom_attended = request.POST.get("groom_attended") == "on"
			bride_attended = request.POST.get("bride_attended") == "on"
			if action == "done" and not (groom_attended or bride_attended):
				messages.error(request, "Tick who attended. If nobody came, mark the session as missed.")
				return here
			session.notes = request.POST.get("notes", "").strip()
			if action == "missed":
				session.status = CounsellingSession.MISSED
				session.groom_attended = session.bride_attended = False
			else:
				session.groom_attended, session.bride_attended = groom_attended, bride_attended
				if action == "done":
					session.status = CounsellingSession.HELD
			if session.started_at is None and action != "save":
				session.started_at = timezone.now()
			session.save()
			if action == "save":
				messages.success(request, "Notes saved.")
				return here
			WeddingStatusHistory.record(
				wedding, request.user, f"counselling_{'held' if action == 'done' else 'missed'}", wedding.status,
				f"{session.date:%d %b %Y}",
			)
			messages.success(request, "Session marked as done." if action == "done" else "Session marked as missed.")
			return redirect("pastor_counselling_couple", wedding_id=wedding.id)

		messages.error(request, "Invalid action.")
		return here

	earlier = wedding.counselling_sessions.exclude(id=session.id).filter(
		status__in=[CounsellingSession.HELD, CounsellingSession.MISSED], date__lte=session.date,
	).order_by("-date", "-time")
	if wedding.counselling_pastor_id != officiant.id:
		earlier = earlier.filter(officiant=officiant)
	return render(request, "pastor/counselling_session.html", {
		"officiant": officiant,
		"wedding": wedding,
		"session": session,
		"earlier": earlier,
		"couple": _couple_details(wedding),
		"is_open": is_open,
		"read_only": read_only,
		"can_work": can_work,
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
			from .services.contacts import contact_error
			from .views import _validate_phone

			phone = request.POST.get("phone", "").strip()
			address = request.POST.get("address", "").strip()
			photo = request.FILES.get("profile_photo")
			error = _validate_phone(phone) or contact_error(phone=phone, officiant=officiant)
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
