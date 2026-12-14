"""
Delete review rules, in one place.

Every Delete button in the admin portal opens a review page built from `build_report()`.
It lists what blocks the deletion (with the step to finish first), what will be removed,
what will change and what stays. `perform_deletion()` then removes the record and keeps a
DeletedRecord snapshot with the reason.

Church staff may delete a record when nothing blocks it, so a mistake can be undone while a
baptism, dedication or wedding is not yet completed (people who were told about it are notified).
Completed and married records are permanent register entries. A system administrator (superuser)
may override the blockers. Each blocker says what the
override does: valid certificates are revoked (never deleted), sacrament records that cannot
exist without a deleted person are deleted with their own snapshot, other links are cleared.
The snapshot records which rules were overridden.
"""
import json
from dataclasses import dataclass, field

from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.serializers.json import DjangoJSONEncoder
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.forms.models import model_to_dict

from base.services.phones import format_phone
from django.urls import reverse

from base.models import (
	ActivityLog,
	BabyDedication,
	Baptism,
	BaptismStatusHistory,
	Certificate,
	DedicationStatusHistory,
	DeletedRecord,
	Officiant,
	Person,
	SacramentStatus,
	Wedding,
	WeddingRequest,
	WeddingStatusHistory,
	active_marriage_for,
	administrator_override_delete,
)

# What a spouse's marital status becomes when their marriage record is deleted by override.
MARITAL_STATUS_OPTIONS = (
	("Single", "Single (the marriage did not happen)"),
	("Divorced", "Divorced"),
	("Widowed", "Widowed"),
	("Married", "Keep Married"),
)


@dataclass
class Blocker:
	message: str
	fix_label: str = ""
	fix_url: str = ""
	override: str = ""  # what happens if a system administrator deletes anyway


@dataclass
class DeletionReport:
	kind: str
	kind_label: str
	obj: object
	label: str
	back_url: str
	summary: list = field(default_factory=list)   # (label, value) pairs describing the record
	blockers: list = field(default_factory=list)  # Blocker
	removed: list = field(default_factory=list)   # what is deleted with it
	changed: list = field(default_factory=list)   # what is updated, not deleted
	kept: list = field(default_factory=list)      # what stays, so nobody worries
	deactivate_label: str = ""                    # offered instead of deleting, if any
	files: list = field(default_factory=list)     # stored files removed after deletion
	spouses: list = field(default_factory=list)   # {"person", "wedding"}: whose marital status the admin chooses
	notices: list = field(default_factory=list)   # (person or officiant, category, message without the reason)

	@property
	def can_delete(self):
		return not self.blockers


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _certificates(obj):
	content_type = ContentType.objects.get_for_model(obj.__class__)
	return Certificate.objects.filter(content_type=content_type, object_id=obj.id)


def _certificate_blockers_and_kept(obj, report):
	for certificate in _certificates(obj):
		if certificate.is_valid:
			report.blockers.append(Blocker(
				f"Certificate {certificate.certificate_number} is still valid. Anyone checking it would be told it is genuine.",
				"Revoke certificate",
				reverse("admin_certificate_list") + f"?q={certificate.certificate_number}",
				override=f"Certificate {certificate.certificate_number} is revoked with your reason, so checking it shows \"revoked\".",
			))
		else:
			report.kept.append(
				f"Revoked certificate {certificate.certificate_number} stays on record, so checking it still shows \"revoked\"."
			)


FINAL_STATUSES = SacramentStatus.FINAL
OPEN_STATUSES = (SacramentStatus.PENDING, SacramentStatus.APPROVED, SacramentStatus.SCHEDULED)


def _status_blocker(report, obj, what):
	"""Completed baptisms/dedications and married weddings are permanent register entries."""
	if obj.status not in FINAL_STATUSES:
		return
	register = getattr(obj, "register_number", None)
	report.blockers.append(Blocker(
		f"This {what} is {obj.status.lower()}. It is a permanent register entry and cannot be deleted.",
		"Open record",
		report.back_url,
		override=(f"The {what} is deleted even though it is {obj.status.lower()}"
				  + (f"; register number {register} will no longer exist." if register else ".")),
	))


def _notify(report, who, category, message, label):
	"""Tell `who` (a Person with a login, or an Officiant) that an open record was removed."""
	if who is None:
		return
	report.notices.append((who, category, message))
	report.changed.append(f"{label} is notified that it was removed, with your reason")


def _notify_people_and_pastors(report, obj, what, people, category):
	if obj.status not in OPEN_STATUSES:
		return
	for person in people:
		if person is not None and (hasattr(person, "member_account") or person.email):
			_notify(report, person, category, f"Your {what} request was removed.", str(person))
	when = getattr(obj, "baptism_date", None) or getattr(obj, "dedication_date", None) or getattr(obj, "wedding_date", None)
	pastors = []
	if obj.status == SacramentStatus.SCHEDULED and obj.officiant_obj_id:
		pastors.append(obj.officiant_obj)
	counselling = getattr(obj, "counselling_pastor", None)
	if counselling is not None and counselling not in pastors:
		pastors.append(counselling)
	for pastor in pastors:
		if pastor.user_id:
			_notify(report, pastor, "system",
					f"The {what} of {report.label.split(' of ', 1)[-1]}"
					+ (f" on {when:%d %b %Y}" if when else "") + " was removed and no longer takes place.",
					f"{pastor} (assigned pastor)")


def _history_line(obj):
	count = obj.history.count() if hasattr(obj, "history") else 0
	return f"{count} history entr{'y' if count == 1 else 'ies'}" if count else ""


WEDDING_FILE_FIELDS = {
	Wedding: ("couple_photo", "groom_health_document", "bride_health_document"),
	WeddingRequest: ("couple_photo", "submitter_health_document", "partner_health_document"),
}


def _unshared_wedding_files(obj):
	"""Uploaded files on this wedding record that no other wedding/request also points to."""
	names = [getattr(obj, name).name for name in WEDDING_FILE_FIELDS[type(obj)] if getattr(obj, name)]
	unshared = []
	for file_name in names:
		in_use = False
		for model, fields in WEDDING_FILE_FIELDS.items():
			query = Q()
			for field_name in fields:
				query |= Q(**{field_name: file_name})
			others = model.objects.filter(query)
			if isinstance(obj, model):
				others = others.exclude(id=obj.id)
			if others.exists():
				in_use = True
				break
		if not in_use:
			unshared.append(file_name)
	return unshared


def person_dependents(person):
	"""
	Records that name this person, and what an override does to each:
	'delete' when the record cannot exist without them, 'unlink' when the link is optional.
	"""
	found = []

	def add(obj, kind, action, role, description, url_name):
		found.append({"obj": obj, "kind": kind, "action": action, "role": role, "description": description,
					  "label": description.split(" (")[0], "url": reverse(url_name, args=[obj.id])})

	for baptism in Baptism.objects.filter(person=person):
		add(baptism, "baptism", "delete", "candidate", f"Baptism of {person} ({baptism.status})", "admin_baptism_review")
	for dedication in BabyDedication.objects.filter(Q(child=person) | Q(father=person) | Q(mother=person)).select_related("child"):
		if dedication.child_id == person.id:
			add(dedication, "dedication", "delete", "child", f"Dedication of {dedication.child} ({dedication.status})",
				"admin_dedication_review")
		else:
			role = "father" if dedication.father_id == person.id else "mother"
			add(dedication, "dedication", "unlink", role, f"Dedication of {dedication.child} ({dedication.status})",
				"admin_dedication_review")
	for wedding in Wedding.objects.filter(Q(groom=person) | Q(bride=person)).select_related("groom", "bride"):
		add(wedding, "wedding", "delete", "groom" if wedding.groom_id == person.id else "bride",
			f"Wedding of {wedding.groom} & {wedding.bride} ({wedding.status})", "admin_wedding_review")
	for wrequest in WeddingRequest.objects.filter(Q(submitter=person) | Q(partner=person)).select_related("submitter"):
		if wrequest.submitter_id == person.id:
			add(wrequest, "wedding-request", "delete", "submitter",
				f"Wedding request by {wrequest.submitter} of {wrequest.created_at:%d %b %Y} ({wrequest.status})",
				"admin_wedding_request_review")
		else:
			add(wrequest, "wedding-request", "unlink", "partner",
				f"Wedding request by {wrequest.submitter} of {wrequest.created_at:%d %b %Y} ({wrequest.status})",
				"admin_wedding_request_review")
	return found


# ---------------------------------------------------------------------------
# One builder per kind of record
# ---------------------------------------------------------------------------

def _wedding(obj):
	report = DeletionReport(
		"wedding", "Wedding", obj, f"Wedding of {obj.groom} & {obj.bride}",
		reverse("admin_wedding_review", args=[obj.id]),
		summary=[("Status", obj.status), ("Date", obj.wedding_date or "Not set"),
				 ("Register no.", obj.register_number or "-")],
	)
	_status_blocker(report, obj, "wedding")
	_notify_people_and_pastors(report, obj, "wedding", (obj.groom, obj.bride), "wedding")
	_certificate_blockers_and_kept(obj, report)
	if history := _history_line(obj):
		report.removed.append(history)
	report.files = _unshared_wedding_files(obj)
	if report.files:
		report.removed.append(f"{len(report.files)} uploaded file(s): couple photo / health documents")
	sessions = obj.counselling_sessions.count()
	if sessions:
		report.removed.append(f"{sessions} counselling session(s), including the pastor's private notes")
	if obj.available_slot_id:
		report.changed.append(f"Wedding slot on {obj.available_slot.date:%d %b %Y} is opened again")
	if obj.wedding_request_id:
		report.removed.append(f"The member's wedding request that led to it ({obj.wedding_request.status.lower()}), "
							  "so the wedding no longer shows in their portal. It gets its own copy in Deleted Records")
	report.kept.append(f"{obj.groom} and {obj.bride} stay in People")
	if obj.status == SacramentStatus.MARRIED:
		report.blockers.append(Blocker(
			f"{obj.groom} and {obj.bride} are recorded as married to each other on their profiles.",
			override="You choose below what each spouse's marital status becomes.",
		))
		report.spouses = [{"person": p, "wedding": obj} for p in (obj.groom, obj.bride)]
	return report


def _wedding_request(obj):
	report = DeletionReport(
		"wedding-request", "Wedding request", obj, f"Wedding request by {obj.submitter} ({obj.created_at:%d %b %Y})",
		reverse("admin_wedding_request_review", args=[obj.id]),
		summary=[("Status", obj.status), ("Partner", obj.partner or "-")],
	)
	if obj.status == SacramentStatus.PENDING:
		_notify_people_and_pastors(report, obj, "wedding", (obj.submitter, obj.partner), "wedding")
	linked = Wedding.objects.filter(wedding_request=obj).exclude(status=SacramentStatus.CANCELLED).first()
	if linked:
		report.blockers.append(Blocker(
			f"It led to a wedding that is {linked.status.lower()}. Delete or cancel that wedding first.",
			"Open wedding", reverse("admin_wedding_review", args=[linked.id]),
			override="The wedding stays, no longer linked to this request.",
		))
	report.files = _unshared_wedding_files(obj)
	if report.files:
		report.removed.append(f"{len(report.files)} uploaded file(s): couple photo / health documents")
	people = ", ".join(str(p) for p in (obj.submitter, obj.partner) if p)
	report.kept.append(f"{people} stay in People")
	return report


def _baptism(obj):
	report = DeletionReport(
		"baptism", "Baptism", obj, f"Baptism of {obj.person}",
		reverse("admin_baptism_review", args=[obj.id]),
		summary=[("Status", obj.status), ("Date", obj.baptism_date or "Not set"),
				 ("Register no.", obj.register_number or "-")],
	)
	_status_blocker(report, obj, "baptism")
	_notify_people_and_pastors(report, obj, "baptism", (obj.person,), "baptism")
	_certificate_blockers_and_kept(obj, report)
	if history := _history_line(obj):
		report.removed.append(history)
	report.kept.append(f"{obj.person} stays in People")
	return report


def _dedication(obj):
	report = DeletionReport(
		"dedication", "Baby dedication", obj, f"Dedication of {obj.child}",
		reverse("admin_dedication_review", args=[obj.id]),
		summary=[("Status", obj.status), ("Date", obj.dedication_date or "Not set"),
				 ("Parents", " & ".join(str(p) for p in obj.parents) or "-"),
				 ("Register no.", obj.register_number or "-")],
	)
	_status_blocker(report, obj, "dedication")
	_notify_people_and_pastors(report, obj, "baby dedication", (obj.father, obj.mother), "dedication")
	_certificate_blockers_and_kept(obj, report)
	if history := _history_line(obj):
		report.removed.append(history)
	people = ", ".join(str(p) for p in [obj.child, *obj.parents])
	report.kept.append(f"{people} stay in People")
	return report


def _person(obj, kind, kind_label, back_name):
	report = DeletionReport(
		kind, kind_label, obj, str(obj), reverse(back_name),
		summary=[("Date of birth", obj.date_of_birth), ("Phone", format_phone(obj.phone) or "-"),
				 ("Active", "Yes" if obj.is_active else "No")],
		deactivate_label="Deactivate instead" if obj.is_active else "",
	)
	for dependent in person_dependents(obj):
		if dependent["action"] == "delete":
			override = f"{dependent['label']} is deleted too, with its own copy in Deleted Records."
		else:
			override = f"{dependent['label']} stays, without this person as {dependent['role']}."
		report.blockers.append(Blocker(
			f"Named in a sacrament record: {dependent['description']}. Sacrament records must keep their people.",
			"Open record", dependent["url"], override=override,
		))
		wedding = dependent["obj"]
		if dependent["kind"] == "wedding" and wedding.status == SacramentStatus.MARRIED:
			spouse = wedding.bride if wedding.groom_id == obj.id else wedding.groom
			report.spouses.append({"person": spouse, "wedding": wedding})
	account = getattr(obj, "member_account", None)
	if account:
		report.removed.append(f"Login account \"{account.user.username}\" and its notifications")
		if account.profile_photo:
			report.removed.append("Profile photo")
			report.files.append(account.profile_photo.name)
		report.changed.append("Activity log entries by this account stay, without the account name")
	return report


def _pastor_only_user(officiant):
	"""The officiant's login, if it exists only for the pastor portal (not staff, not a member)."""
	user = officiant.user
	if user is None or user.is_staff or user.is_superuser or hasattr(user, "member_account"):
		return None
	return user


def _officiant(obj):
	report = DeletionReport(
		"officiant", "Officiant", obj, str(obj), reverse("admin_officiant_list"),
		summary=[("Active", "Yes" if obj.is_active else "No")],
		deactivate_label="Deactivate instead" if obj.is_active else "",
	)
	label = str(obj)
	counts = (
		("baptism", Baptism.objects.filter(Q(officiant_obj=obj) | Q(officiant=label)).count()),
		("dedication", BabyDedication.objects.filter(Q(officiant_obj=obj) | Q(officiant=label)).count()),
		("wedding", Wedding.objects.filter(Q(officiant_obj=obj) | Q(officiant=label)).count()),
	)
	for what, count in counts:
		if count:
			report.blockers.append(Blocker(
				f"Officiated {count} {what}{'s' if count != 1 else ''}. Their name and signature must stay on those records.",
				override=f"Those {what}s keep the printed name \"{label}\" but lose the link, so a certificate printed "
						 "again later has no signature.",
			))
	if obj.signature_image:
		report.removed.append("Signature image")
		report.files.append(obj.signature_image.name)
	if _pastor_only_user(obj):
		report.removed.append(f"Pastor portal login \"{obj.user.username}\" and its notifications")
	elif obj.user_id:
		report.changed.append(f"Login \"{obj.user.username}\" stays (it is also a staff or member account) but loses pastor access")
	away = obj.unavailability.count()
	if away:
		report.removed.append(f"{away} away period{'s' if away != 1 else ''}")
	sessions = obj.counselling_sessions.count()
	if sessions:
		report.blockers.append(Blocker(
			f"Led {sessions} counselling session{'s' if sessions != 1 else ''}. The record of who counselled each couple must stay.",
			override="The sessions stay with their dates and attendance, without the pastor's name.",
		))
	counselling = obj.counselling_weddings.filter(status__in=[SacramentStatus.APPROVED, SacramentStatus.SCHEDULED]).count()
	if counselling:
		report.changed.append(f"{counselling} open wedding(s) will need a new counselling pastor")
	return report


def user_roles(user):
	roles = []
	if user.is_superuser:
		roles.append("System administrator")
	if user.is_staff:
		roles.append("Church staff")
	if getattr(user, "officiant_profile", None) is not None:
		roles.append("Pastor")
	if getattr(user, "member_account", None) is not None:
		roles.append("Member")
	return roles


def _user(obj):
	"""A login account. Only the login goes: the member's record or the pastor's officiant record stays."""
	name = obj.get_full_name() or obj.username
	report = DeletionReport(
		"user", "User account", obj, f"{obj.username} ({name})" if name != obj.username else obj.username,
		reverse("admin_user_list"),
		summary=[
			("Username", obj.username), ("Name", obj.get_full_name() or "-"), ("Email", obj.email or "-"),
			("Roles", ", ".join(user_roles(obj)) or "-"), ("Active", "Yes" if obj.is_active else "No"),
			("Joined", obj.date_joined.date()), ("Last sign-in", obj.last_login.date() if obj.last_login else "Never"),
		],
		deactivate_label="Deactivate instead" if obj.is_active else "",
	)
	report.removed.append(f"Login \"{obj.username}\": they can no longer sign in")
	notifications = obj.member_notifications.count()
	if notifications:
		report.removed.append(f"{notifications} notification{'s' if notifications != 1 else ''}")
	account = getattr(obj, "member_account", None)
	if account is not None:
		report.removed.append(f"The link between this login and the member record of {account.person}")
		if account.profile_photo:
			report.removed.append("Member profile photo")
			report.files.append(account.profile_photo.name)
		report.kept.append(f"Member record of {account.person}, with their baptism, dedication and wedding records. "
						   "They can be given a new login later")
	admin_profile = getattr(obj, "admin_profile", None)
	if admin_profile is not None and admin_profile.profile_photo:
		report.removed.append("Staff profile photo")
		report.files.append(admin_profile.profile_photo.name)
	officiant = getattr(obj, "officiant_profile", None)
	if officiant is not None:
		report.changed.append(f"{officiant} stays as an officiant, with every assignment and counselling session, "
							  "but without a pastor portal login")
	actions = (ActivityLog.objects.filter(actor=obj).count()
			   + sum(model.objects.filter(actor=obj).count()
					 for model in (BaptismStatusHistory, DedicationStatusHistory, WeddingStatusHistory)))
	if actions:
		report.changed.append(f"{actions} history and activity entries made by this account stay, without the account "
							  "name (the username is kept in Deleted Records)")
	report.kept.append("Sign-in history, which keeps the username")
	return report


KINDS = {
	"wedding": (Wedding.objects.select_related("groom", "bride", "available_slot"), _wedding, "admin_wedding_list"),
	"wedding-request": (WeddingRequest.objects.select_related("submitter", "partner"), _wedding_request, "admin_wedding_list"),
	"baptism": (Baptism.objects.select_related("person"), _baptism, "admin_baptism_list"),
	"dedication": (BabyDedication.objects.select_related("child", "father", "mother"), _dedication, "admin_dedication_list"),
	"member": (Person.objects.filter(is_member=True), lambda o: _person(o, "member", "Member", "admin_member_list"), "admin_member_list"),
	"kid": (Person.objects.filter(is_child_profile=True), lambda o: _person(o, "kid", "Child profile", "admin_kid_list"), "admin_kid_list"),
	# Anyone on the People list (members, visitors, children, parents and partners named on requests).
	"person": (Person.objects.all(), lambda o: _person(o, "person", "Person", "admin_person_list"), "admin_person_list"),
	"officiant": (Officiant.objects.all(), _officiant, "admin_officiant_list"),
	"user": (User.objects.all(), _user, "admin_user_list"),
}


def get_record(kind, pk):
	queryset, _, _ = KINDS[kind]
	return queryset.get(pk=pk)


def build_report(kind, obj):
	_, builder, _ = KINDS[kind]
	return builder(obj)


def list_url(kind):
	return reverse(KINDS[kind][2])


# ---------------------------------------------------------------------------
# Deleting
# ---------------------------------------------------------------------------

def _snapshot(report):
	obj = report.obj
	if isinstance(obj, User):
		# Never copy the password hash or permissions.
		fields = {name: getattr(obj, name) for name in (
			"username", "first_name", "last_name", "email", "is_active", "is_staff", "is_superuser",
			"date_joined", "last_login")}
		fields["roles"] = user_roles(obj)
		data = {"fields": fields, "summary": report.summary}
		return json.loads(json.dumps(data, cls=DjangoJSONEncoder, default=str))
	data = {"fields": model_to_dict(obj), "summary": report.summary}
	if isinstance(obj, (Wedding, Baptism, BabyDedication)):
		data["history"] = [
			{"when": entry.created_at, "action": entry.action, "from": entry.from_status,
			 "to": entry.to_status, "comment": entry.comment}
			for entry in obj.history.all()
		]
	if isinstance(obj, Wedding):
		# Dates and attendance only: the pastor's counselling notes are private and are not copied.
		data["counselling_sessions"] = list(obj.counselling_sessions.values(
			"date", "time", "location", "status", "groom_attended", "bride_attended",
		))
	if isinstance(obj, (Wedding, Baptism, BabyDedication)):
		data["certificates"] = list(_certificates(obj).values_list("certificate_number", flat=True))
	return json.loads(json.dumps(data, cls=DjangoJSONEncoder, default=str))


def perform_deletion(report, user, reason, override=False, marital_choices=None):
	"""
	Delete the record and keep a DeletedRecord copy. With blockers, only an override
	(the view lets superusers only) goes ahead; the override is done in the same transaction.
	"""
	if report.blockers and not override:
		raise ValidationError("This record has unfinished steps; only a system administrator override can delete it.")
	overridden = [b.message for b in report.blockers] if override else []
	with transaction.atomic():
		deleted_with = _apply_override(report, user, reason) if overridden else []
		record = _delete_record(report, user, reason, overridden, deleted_with)
		_send_notices(report, reason)
		if overridden and report.spouses:
			changes = _apply_marital_choices(report, marital_choices or {})
			record.snapshot["override"]["marital_status"] = changes
			record.save(update_fields=["snapshot"])
			ActivityLog.objects.create(
				actor=user, action="update", category=ActivityLog.CAT_MEMBER,
				description=("Marital status after deleting " + report.label + ": " + "; ".join(changes))[:400],
				audience=ActivityLog.AUDIENCE_LOG,  # follows the deletion notice
			)
		return record


def _send_notices(report, reason):
	from base._log import notify_member, notify_officiant
	for who, category, message in report.notices:
		text = f"{message} Reason: {reason}"
		if isinstance(who, Officiant):
			notify_officiant(who, text)
			transaction.on_commit(lambda who=who, text=text: _email_pastor(who, text))
		else:
			notify_member(who, category, text)
			transaction.on_commit(lambda who=who, text=text: _email_person(who, text))


def _email_person(person, text):
	try:
		from base import notifications
		notifications.send_record_removed(person, text)
	except Exception:
		pass  # The in-app notification is already there; a mail problem must not undo the deletion.


def _email_pastor(officiant, text):
	try:
		from base import notifications
		notifications.send_officiant_update(officiant, "Service removed from your schedule", text)
	except Exception:
		pass  # The in-app notification is already there; a mail problem must not undo the deletion.


def _apply_marital_choices(report, choices):
	"""Set each surviving spouse's marital status as the administrator chose (default Single)."""
	allowed = {value for value, _ in MARITAL_STATUS_OPTIONS}
	changes = []
	for item in report.spouses:
		person = Person.objects.filter(id=item["person"].id).first()
		if person is None:
			continue
		status = choices.get(str(person.id), "Single")
		status = status if status in allowed else "Single"
		if status == "Married":
			changes.append(f"{person}: kept Married")
			continue
		if active_marriage_for(person) is not None:
			changes.append(f"{person}: kept Married (another marriage is still on record)")
			continue
		previous = person.marital_status
		person.marital_status = status
		person.spouse_name = ""
		person.save(update_fields=["marital_status", "spouse_name", "updated_at"])
		changes.append(f"{person}: {previous} -> {status}")
	return changes


def _revoke_certificates(obj, reason):
	if not isinstance(obj, (Wedding, Baptism, BabyDedication)):
		return
	_certificates(obj).filter(is_valid=True).update(
		is_valid=False, revoked_reason=f"Record deleted by the system administrator: {reason}"[:1000],
	)


def _apply_override(report, user, reason):
	"""Do what each blocker's override text promises. Returns labels of records deleted along with it."""
	obj = report.obj
	_revoke_certificates(obj, reason)
	deleted_with = []
	if isinstance(obj, Person):
		for dependent in person_dependents(obj):
			record = dependent["obj"]
			if dependent["action"] == "unlink":
				model = type(record)
				model.objects.filter(id=record.id).update(**{dependent["role"]: None})
				if isinstance(record, BabyDedication) and not record.single_parent_reason:
					model.objects.filter(id=record.id).update(
						single_parent_reason="Parent record deleted by the system administrator.")
				continue
			try:
				record = type(record).objects.get(id=record.id)  # may already be gone with an earlier dependent
			except type(record).DoesNotExist:
				continue
			sub_report = build_report(dependent["kind"], record)
			_revoke_certificates(record, reason)
			_delete_record(sub_report, user, f"Deleted along with {report.label}: {reason}",
						   [b.message for b in sub_report.blockers], [])
			deleted_with.append(sub_report.label)
	# Officiant, wedding request and wedding links are cleared by the database (SET_NULL).
	return deleted_with


def _delete_record(report, user, reason, overridden, deleted_with):
	obj = report.obj
	snapshot = _snapshot(report)
	if overridden:
		snapshot["override"] = {"rules_overridden": overridden, "deleted_with_it": deleted_with}
	record_id = str(obj.pk)  # Django clears the pk once the row is deleted.
	if isinstance(obj, Wedding) and obj.available_slot_id:
		type(obj.available_slot).objects.filter(id=obj.available_slot_id).update(is_available=True)
	linked_request_id = obj.wedding_request_id if isinstance(obj, Wedding) else None
	linked_user = None
	if isinstance(obj, Person):
		account = getattr(obj, "member_account", None)
		linked_user = account.user if account else None
	elif isinstance(obj, Officiant):
		linked_user = _pastor_only_user(obj)
	storage = _storage_for(obj)
	if overridden:
		with administrator_override_delete():
			models.Model.delete(obj)  # past the "only cancelled records" guards, for this deletion only
	else:
		obj.delete()
	if linked_user is not None:
		linked_user.delete()
	if linked_request_id:
		# The request that led to this wedding goes too: otherwise the couple's portal still shows the wedding.
		wrequest = WeddingRequest.objects.filter(id=linked_request_id).first()
		if wrequest is not None:
			sub_report = build_report("wedding-request", wrequest)
			_delete_record(sub_report, user, f"Deleted along with {report.label}: {reason}", [], [])
	record = DeletedRecord.objects.create(
		record_type=report.kind_label,
		record_id=record_id,
		record_label=report.label,
		reason=reason,
		snapshot=snapshot,
		deleted_by=user,
	)
	note = f" Override of {len(overridden)} rule(s)." if overridden else ""
	if deleted_with:
		note += f" Also deleted: {', '.join(deleted_with)}."
	ActivityLog.objects.create(
		actor=user, action="delete", category=_log_category(obj),
		description=f"{report.kind_label} deleted: {report.label}. Reason: {reason}.{note}"[:400],
		# A deleted login is account housekeeping (system administrators for staff logins); any record is news.
		audience=ActivityLog.account_audience(obj) if isinstance(obj, User) else ActivityLog.AUDIENCE_OFFICE,
	)
	# Files go only once the database change is committed.
	files = list(report.files)
	transaction.on_commit(lambda: _remove_files(storage, files))
	return record


def _storage_for(obj):
	for field_obj in obj._meta.fields:
		if hasattr(field_obj, "storage"):
			return field_obj.storage
	account = getattr(obj, "member_account", None) if isinstance(obj, Person) else None
	if account is not None:
		return account._meta.get_field("profile_photo").storage
	from django.core.files.storage import default_storage
	return default_storage


def _remove_files(storage, names):
	for name in names:
		try:
			if name and storage.exists(name):
				storage.delete(name)
		except Exception:
			pass  # A missing or locked file must not undo a completed deletion.


def _log_category(obj):
	if isinstance(obj, Baptism):
		return ActivityLog.CAT_BAPTISM
	if isinstance(obj, BabyDedication):
		return ActivityLog.CAT_DEDICATION
	if isinstance(obj, (Wedding, WeddingRequest)):
		return ActivityLog.CAT_WEDDING
	if isinstance(obj, Person):
		return ActivityLog.CAT_MEMBER
	if isinstance(obj, User):
		return ActivityLog.CAT_AUTH
	return ActivityLog.CAT_SYSTEM
