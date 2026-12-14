"""
A pastor's commitments (services they officiate and counselling sessions they lead),
clash checks used whenever staff or a pastor puts something in the diary, and the list
of services that are waiting for an officiant.
"""
from dataclasses import dataclass, field
from datetime import date as date_type, time as time_type
from typing import Optional

from django.db.models import Q
from django.urls import reverse

from base.models import (
	BabyDedication, Baptism, CounsellingSession, OfficiantUnavailability, SacramentStatus, Wedding,
)


@dataclass
class Commitment:
	kind: str            # "baptism", "dedication", "wedding" or "counselling"
	kind_label: str
	record: object
	date: date_type
	time: Optional[time_type]
	title: str
	status: str
	staff_url: str
	can_decline: bool = False
	awaiting_reply: bool = False  # assigned but the pastor has not accepted yet
	can_mark_held: bool = False   # the date has come and the pastor has not yet confirmed it took place
	held_at: Optional[object] = None
	details: list = field(default_factory=list)  # (label, value) pairs for the pastor's day sheet

	@property
	def key(self):
		return (self.kind, self.record.pk)

	@property
	def time_label(self):
		return self.time.strftime("%H:%M") if self.time else "Time not set"


def _can_mark_held(record, day):
	from django.utils import timezone
	return (
		record.status == SacramentStatus.SCHEDULED and day is not None
		and day <= timezone.localdate() and not record.held_confirmed_at
	)


def _slot_time(record):
	return record.available_slot.time if record.available_slot_id else None


def _baptisms(officiant, start, end):
	qs = Baptism.objects.filter(
		officiant_obj=officiant, status__in=[SacramentStatus.SCHEDULED, SacramentStatus.COMPLETED],
		baptism_date__isnull=False,
	).select_related("person", "available_slot")
	if start:
		qs = qs.filter(baptism_date__gte=start)
	if end:
		qs = qs.filter(baptism_date__lte=end)
	for b in qs:
		details = [("Candidate", str(b.person)), ("Location", b.location or "-"), ("Witnesses", b.witnesses or "-")]
		if b.register_number:
			details.append(("Register no.", b.register_number))
		yield Commitment(
			"baptism", "Baptism", b, b.baptism_date, _slot_time(b), f"Baptism of {b.person}", b.status,
			reverse("admin_baptism_review", args=[b.id]),
			can_decline=b.status == SacramentStatus.SCHEDULED, awaiting_reply=b.awaiting_officiant_reply, details=details,
			can_mark_held=_can_mark_held(b, b.baptism_date), held_at=b.held_confirmed_at,
		)


def _dedications(officiant, start, end):
	qs = BabyDedication.objects.filter(
		officiant_obj=officiant, status__in=[SacramentStatus.SCHEDULED, SacramentStatus.COMPLETED],
		dedication_date__isnull=False,
	).select_related("child", "father", "mother", "available_slot")
	if start:
		qs = qs.filter(dedication_date__gte=start)
	if end:
		qs = qs.filter(dedication_date__lte=end)
	for d in qs:
		details = [
			("Child", f"{d.child} (born {d.child.date_of_birth:%d %b %Y})"),
			("Father", str(d.father) if d.father else "-"),
			("Mother", str(d.mother) if d.mother else "-"),
		]
		if d.single_parent_reason:
			details.append(("Single parent", d.single_parent_reason))
		details.append(("Scripture", f"{d.scripture_reference}: {d.scripture_text}".strip(": ")))
		yield Commitment(
			"dedication", "Dedication", d, d.dedication_date, _slot_time(d), f"Dedication of {d.child}", d.status,
			reverse("admin_dedication_review", args=[d.id]),
			can_decline=d.status == SacramentStatus.SCHEDULED, awaiting_reply=d.awaiting_officiant_reply, details=details,
			can_mark_held=_can_mark_held(d, d.dedication_date), held_at=d.held_confirmed_at,
		)


def _weddings(officiant, start, end):
	qs = Wedding.objects.filter(
		officiant_obj=officiant,
		status__in=[SacramentStatus.APPROVED, SacramentStatus.SCHEDULED, SacramentStatus.MARRIED],
		wedding_date__isnull=False,
	).exclude(marriage_resolution=Wedding.RESOLUTION_ANNULLED).select_related("groom", "bride")
	if start:
		qs = qs.filter(wedding_date__gte=start)
	if end:
		qs = qs.filter(wedding_date__lte=end)
	for w in qs:
		details = [
			("Couple", f"{w.groom} & {w.bride}"),
			("Witnesses", w.witnesses or "-"),
			("Counselling", "Signed off" if w.counselling_completed else "Not signed off"),
			("Civil marriage", f"{w.civil_marriage_date:%d %b %Y}" if w.civil_marriage_recorded else "Not recorded"),
		]
		yield Commitment(
			"wedding", "Wedding", w, w.wedding_date, w.wedding_time, f"Wedding of {w.groom} & {w.bride}", w.status,
			reverse("admin_wedding_review", args=[w.id]),
			can_decline=w.status in (SacramentStatus.APPROVED, SacramentStatus.SCHEDULED),
			awaiting_reply=w.awaiting_officiant_reply, details=details,
			can_mark_held=_can_mark_held(w, w.wedding_date), held_at=w.held_confirmed_at,
		)


def _sessions(officiant, start, end):
	qs = CounsellingSession.objects.filter(
		officiant=officiant, status__in=[CounsellingSession.SCHEDULED, CounsellingSession.HELD],
	).select_related("wedding__groom", "wedding__bride")
	if start:
		qs = qs.filter(date__gte=start)
	if end:
		qs = qs.filter(date__lte=end)
	for s in qs:
		w = s.wedding
		details = [("Couple", f"{w.groom} & {w.bride}"), ("Location", s.location or "-"), ("Topic", s.topic or "-")]
		yield Commitment(
			"counselling", "Counselling", s, s.date, s.time, f"Counselling: {w.groom} & {w.bride}", s.status,
			reverse("admin_wedding_review", args=[w.id]), details=details,
		)


def assignments_for(officiant, start=None, end=None, kinds=None):
	"""Everything in a pastor's diary between start and end (inclusive), sorted by date and time."""
	sources = {"baptism": _baptisms, "dedication": _dedications, "wedding": _weddings, "counselling": _sessions}
	items = []
	for kind, source in sources.items():
		if kinds is None or kind in kinds:
			items.extend(source(officiant, start, end))
	items.sort(key=lambda c: (c.date, c.time or time_type(0, 0), c.kind))
	return items


def unavailability_on(officiant, day):
	return OfficiantUnavailability.objects.filter(officiant=officiant, start_date__lte=day, end_date__gte=day).first()


def check_officiant(officiant, day, time=None, exclude=None, shared_slot=None):
	"""
	Can this pastor take on something on `day` at `time`? Returns (blockers, warnings).
	Blocked: the pastor marked the day unavailable, or already has something at the same time.
	Warned: the pastor has other things that day at another (or unknown) time.
	`exclude` is the record being (re)scheduled, so it does not clash with itself.
	`shared_slot` is the baptism or dedication date being booked: one service day hosts many candidates
	or families, so others on that same date are the same service, not a clash.
	"""
	blockers, warnings = [], []
	if officiant is None or day is None:
		return blockers, warnings
	away = unavailability_on(officiant, day)
	if away:
		reason = f": {away.reason}" if away.reason else ""
		blockers.append(
			f"{officiant} is unavailable from {away.start_date:%d %b} to {away.end_date:%d %b %Y}{reason}."
		)
	exclude_pk = getattr(exclude, "pk", None)
	for item in assignments_for(officiant, day, day):
		if exclude_pk is not None and item.record.pk == exclude_pk:
			continue
		if item.status in (SacramentStatus.COMPLETED, SacramentStatus.MARRIED, CounsellingSession.HELD):
			continue
		if (shared_slot is not None and item.kind in ("baptism", "dedication")
				and getattr(item.record, "available_slot_id", None) == shared_slot.pk):
			continue  # same baptism / dedication service: many people are baptised or dedicated together
		if time is not None and item.time == time:
			blockers.append(f"{officiant} already has {item.title.lower()} at {item.time_label} that day.")
		else:
			warnings.append(f"{officiant} also has {item.title.lower()} that day ({item.time_label}).")
	return blockers, warnings


def needs_officiant():
	"""Open services whose officiant declined or was removed, oldest date first."""
	items = []
	for b in Baptism.objects.filter(status=SacramentStatus.SCHEDULED, officiant_obj__isnull=True).select_related("person"):
		items.append(("Baptism", f"Baptism of {b.person}", b.baptism_date, reverse("admin_baptism_review", args=[b.id])))
	for d in BabyDedication.objects.filter(status=SacramentStatus.SCHEDULED, officiant_obj__isnull=True).select_related("child"):
		items.append(("Dedication", f"Dedication of {d.child}", d.dedication_date, reverse("admin_dedication_review", args=[d.id])))
	# Approved weddings normally get their officiant when scheduled, so only those whose officiant declined count.
	open_weddings = Wedding.objects.filter(officiant_obj__isnull=True).filter(
		Q(status=SacramentStatus.SCHEDULED)
		| Q(status=SacramentStatus.APPROVED, history__action="officiant_declined")
	).distinct().select_related("groom", "bride")
	for w in open_weddings:
		items.append(("Wedding", f"Wedding of {w.groom} & {w.bride}", w.wedding_date, reverse("admin_wedding_review", args=[w.id])))
	items.sort(key=lambda row: row[2] or date_type.max)
	return [{"kind": k, "title": t, "date": d, "url": u} for k, t, d, u in items]


def awaiting_reply():
	"""Upcoming services whose assigned pastor has not accepted yet, soonest first (for the church office)."""
	from django.utils import timezone
	today = timezone.localdate()
	items = []
	for b in Baptism.objects.filter(status=SacramentStatus.SCHEDULED, officiant_obj__isnull=False,
								  officiant_confirmed_at__isnull=True).select_related("person", "officiant_obj"):
		items.append((f"Baptism of {b.person}", b.baptism_date, b.officiant_obj, reverse("admin_baptism_review", args=[b.id])))
	for d in BabyDedication.objects.filter(status=SacramentStatus.SCHEDULED, officiant_obj__isnull=False,
										   officiant_confirmed_at__isnull=True).select_related("child", "officiant_obj"):
		items.append((f"Dedication of {d.child}", d.dedication_date, d.officiant_obj, reverse("admin_dedication_review", args=[d.id])))
	for w in Wedding.objects.filter(status__in=[SacramentStatus.APPROVED, SacramentStatus.SCHEDULED],
								   officiant_obj__isnull=False, officiant_confirmed_at__isnull=True,
								   ).select_related("groom", "bride", "officiant_obj"):
		items.append((f"Wedding of {w.groom} & {w.bride}", w.wedding_date, w.officiant_obj, reverse("admin_wedding_review", args=[w.id])))
	items = [row for row in items if row[1] is None or row[1] >= today]
	items.sort(key=lambda row: row[1] or date_type.max)
	return [{"title": t, "date": d, "officiant": o, "url": u} for t, d, o, u in items]


def ready_to_record():
	"""Scheduled services the officiant confirmed took place, waiting for the office to record them."""
	items = []
	for b in Baptism.objects.filter(status=SacramentStatus.SCHEDULED, held_confirmed_at__isnull=False
								  ).select_related("person", "officiant_obj"):
		items.append((f"Baptism of {b.person}", b.baptism_date, b.officiant_obj, reverse("admin_baptism_review", args=[b.id])))
	for d in BabyDedication.objects.filter(status=SacramentStatus.SCHEDULED, held_confirmed_at__isnull=False
										   ).select_related("child", "officiant_obj"):
		items.append((f"Dedication of {d.child}", d.dedication_date, d.officiant_obj, reverse("admin_dedication_review", args=[d.id])))
	for w in Wedding.objects.filter(status=SacramentStatus.SCHEDULED, held_confirmed_at__isnull=False
								   ).select_related("groom", "bride", "officiant_obj"):
		items.append((f"Wedding of {w.groom} & {w.bride}", w.wedding_date, w.officiant_obj, reverse("admin_wedding_review", args=[w.id])))
	items.sort(key=lambda row: row[1] or date_type.max)
	return [{"title": t, "date": d, "officiant": o, "url": u} for t, d, o, u in items]
