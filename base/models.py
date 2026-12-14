import contextlib
import contextvars
import uuid

from base.services.phones import normalize_phone
from django.contrib.auth.models import User
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone


class UUIDTimestampModel(models.Model):
	id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		abstract = True


class Person(UUIDTimestampModel):
	GENDER_CHOICES = (
		("Male", "Male"),
		("Female", "Female"),
		("Other", "Other"),
	)
	MARITAL_STATUS_CHOICES = (
		("Single", "Single"),
		("Married", "Married"),
		("Widowed", "Widowed"),
		("Divorced", "Divorced"),
	)

	first_name = models.CharField(max_length=100)
	last_name = models.CharField(max_length=100)
	gender = models.CharField(max_length=10, choices=GENDER_CHOICES)
	# Not asked for every person (e.g. a parent named on a dedication); forms that rely on age require it.
	date_of_birth = models.DateField(null=True, blank=True)
	nationality = models.CharField(max_length=80, blank=True)
	country = models.CharField(max_length=80, blank=True)
	province = models.CharField(max_length=80, blank=True)
	district = models.CharField(max_length=80, blank=True)
	sector = models.CharField(max_length=80, blank=True)
	cell = models.CharField(max_length=80, blank=True)
	village = models.CharField(max_length=80, blank=True)
	phone = models.CharField(max_length=30, blank=True)
	email = models.EmailField(blank=True)
	address = models.TextField(blank=True)
	marital_status = models.CharField(max_length=20, choices=MARITAL_STATUS_CHOICES, default="Single")
	spouse_name = models.CharField(max_length=200, blank=True)
	occupation = models.CharField(max_length=120, blank=True)
	emergency_contact_name = models.CharField(max_length=200, blank=True)
	emergency_contact_phone = models.CharField(max_length=30, blank=True)
	is_member = models.BooleanField(default=False)
	is_child_profile = models.BooleanField(default=False)
	is_visitor = models.BooleanField(default=False)
	first_visit_date = models.DateField(null=True, blank=True)
	visit_count = models.PositiveIntegerField(default=1)
	visitor_notes = models.TextField(blank=True)
	date_joined = models.DateField(null=True, blank=True)
	is_active = models.BooleanField(default=True)

	class Meta:
		ordering = ["last_name", "first_name"]

	def __str__(self):
		return f"{self.first_name} {self.last_name}".strip()

	def save(self, *args, **kwargs):
		# Numbers are stored with their country code (+250788123456), however they were typed.
		self.phone = normalize_phone(self.phone)
		self.emergency_contact_phone = normalize_phone(self.emergency_contact_phone)
		super().save(*args, **kwargs)


class MemberAccount(UUIDTimestampModel):
	user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="member_account")
	person = models.OneToOneField(Person, on_delete=models.CASCADE, related_name="member_account")
	profile_photo = models.ImageField(upload_to="member_profiles/", blank=True)
	privacy_consent_at = models.DateTimeField(null=True, blank=True, help_text="When the member agreed to the privacy notice.")

	def __str__(self):
		return self.user.username


class AdminProfile(UUIDTimestampModel):
	user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="admin_profile")
	profile_photo = models.ImageField(upload_to="admin_profiles/", blank=True)

	class Meta:
		ordering = ["user__username"]

	def __str__(self):
		return f"Admin Profile - {self.user.username}"


def split_officiant_name(full_name, title=""):
	"""'Pst. Regis Ntwari' -> ('Regis', 'Ntwari'): drops a title typed into the name, splits at the first space."""
	words = (full_name or "").split()
	known = {t.lower().rstrip(".") for t in OFFICIANT_TITLES} | {(title or "").lower().rstrip(".")}
	while len(words) > 1 and words[0].lower().rstrip(".") in known:
		words.pop(0)
	if not words:
		return "", ""
	return words[0], " ".join(words[1:])


OFFICIANT_TITLES = ["Pastor", "Pst.", "Rev.", "Reverend", "Bishop", "Apostle", "Evangelist", "Elder", "Deacon", "Dr."]


class Officiant(UUIDTimestampModel):
	GENDER_CHOICES = [("Male", "Male"), ("Female", "Female")]

	# Full name as printed on certificates; kept in step with first_name + last_name on save.
	name = models.CharField(max_length=150, unique=True)
	title = models.CharField(max_length=80, blank=True)
	first_name = models.CharField(max_length=75, blank=True)
	last_name = models.CharField(max_length=75, blank=True)
	gender = models.CharField(max_length=10, choices=GENDER_CHOICES, blank=True)
	phone = models.CharField(max_length=20, blank=True)
	address = models.TextField(blank=True)
	profile_photo = models.ImageField(upload_to="officiant_profiles/", blank=True)
	signature_image = models.ImageField(upload_to="officiant_signatures/", blank=True)
	is_active = models.BooleanField(default=True)
	# A pastor's own login: a normal (non-staff) account linked to this officiant.
	user = models.OneToOneField(
		User, on_delete=models.SET_NULL, null=True, blank=True, related_name="officiant_profile",
	)

	class Meta:
		ordering = ["name"]

	def __str__(self):
		return f"{self.title} {self.name}".strip()

	@property
	def initials(self):
		return f"{self.first_name[:1]}{self.last_name[:1]}".upper() or self.name[:1].upper()

	def save(self, *args, **kwargs):
		if self.first_name or self.last_name:
			self.first_name, self.last_name = self.first_name.strip(), self.last_name.strip()
			self.name = f"{self.first_name} {self.last_name}".strip()
		elif self.name:
			self.first_name, self.last_name = split_officiant_name(self.name, self.title)
			self.name = f"{self.first_name} {self.last_name}".strip() or self.name
		self.phone = normalize_phone(self.phone)
		update_fields = kwargs.get("update_fields")
		if update_fields is not None and {"first_name", "last_name", "name"} & set(update_fields):
			kwargs["update_fields"] = set(update_fields) | {"first_name", "last_name", "name"}
		super().save(*args, **kwargs)


class OfficiantUnavailability(UUIDTimestampModel):
	"""Dates a pastor cannot officiate or counsel (travel, leave, illness...)."""
	officiant = models.ForeignKey(Officiant, on_delete=models.CASCADE, related_name="unavailability")
	start_date = models.DateField()
	end_date = models.DateField()
	reason = models.CharField(max_length=200, blank=True)

	class Meta:
		ordering = ["start_date"]

	def __str__(self):
		return f"{self.officiant}: {self.start_date} to {self.end_date}"

	def covers(self, day):
		return self.start_date <= day <= self.end_date


class SacramentStatus:
	PENDING = "Pending"
	APPROVED = "Approved"
	REJECTED = "Rejected"
	SCHEDULED = "Scheduled"
	COMPLETED = "Completed"
	CANCELLED = "Cancelled"
	MARRIED = "Married"

	CHOICES = (
		(PENDING, PENDING),
		(APPROVED, APPROVED),
		(REJECTED, REJECTED),
		(SCHEDULED, SCHEDULED),
		(COMPLETED, COMPLETED),
		(CANCELLED, CANCELLED),
		(MARRIED, MARRIED),
	)
	# Permanent register entries: these are never deleted (except by a system administrator override).
	FINAL = (COMPLETED, MARRIED)


class RegisterCounter(models.Model):
	"""
	The last register number ever issued per prefix (e.g. "MAR-2026-"). Numbers are never reused, even when
	the record that held one is deleted, so the register sequence stays auditable.
	"""
	prefix = models.CharField(max_length=20, unique=True)
	last_number = models.PositiveIntegerField(default=0)

	def __str__(self):
		return f"{self.prefix}{self.last_number:04d}"


def _highest_live_number(model, prefix):
	last = (
		model.objects.filter(register_number__startswith=prefix)
		.order_by("-register_number")
		.values_list("register_number", flat=True)
		.first()
	)
	return int(last.rsplit("-", 1)[1]) if last else 0


def issue_register_number(prefix, model):
	"""Next register number for `prefix`: one past the highest ever issued, deleted records included."""
	from django.db import transaction
	with transaction.atomic():
		counter, _ = RegisterCounter.objects.select_for_update().get_or_create(prefix=prefix)
		counter.last_number = max(counter.last_number, _highest_live_number(model, prefix)) + 1
		counter.save(update_fields=["last_number"])
	return f"{prefix}{counter.last_number:04d}"


class ProtectedSacramentModel(UUIDTimestampModel):
	class Meta:
		abstract = True

	def delete(self, *args, **kwargs):
		raise ValidationError("Historical sacramental records cannot be deleted.")


class OfficiantReplyMixin:
	"""
	Tracks whether the assigned officiant has accepted the service. `officiant_confirmed_at` is cleared
	whenever the officiant or the date changes, so the pastor always accepts the service as it now stands.
	"""
	OFFICIANT_REPLY_STATUSES = (SacramentStatus.SCHEDULED,)
	SERVICE_DATE_FIELD = None  # set by each model

	def _reply_key(self):
		fields = ("officiant_obj_id", self.SERVICE_DATE_FIELD)
		if any(f not in self.__dict__ for f in fields):
			return None  # deferred field: cannot tell what changed
		return tuple(self.__dict__[f] for f in fields)

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self._loaded_reply_key = self._reply_key()

	def save(self, *args, **kwargs):
		loaded, current = getattr(self, "_loaded_reply_key", None), self._reply_key()
		if (loaded is not None and current is not None and loaded != current
				and (self.officiant_confirmed_at or self.held_confirmed_at)):
			# A new officiant or date: the earlier acceptance and "service held" no longer apply.
			self.officiant_confirmed_at = None
			self.held_confirmed_at = None
			self.held_note = ""
			if kwargs.get("update_fields") is not None:
				kwargs["update_fields"] = list(kwargs["update_fields"]) + [
					"officiant_confirmed_at", "held_confirmed_at", "held_note",
				]
		super().save(*args, **kwargs)
		self._loaded_reply_key = self._reply_key()

	@property
	def awaiting_officiant_reply(self):
		"""An officiant is assigned to an open service but has not accepted it yet."""
		return (
			bool(self.officiant_obj_id) and not self.officiant_confirmed_at
			and self.status in self.OFFICIANT_REPLY_STATUSES
		)


class BlackoutDate(UUIDTimestampModel):
	"""Dates blocked off for sacraments (holidays, maintenance, etc.)"""
	ACTIVITY_BAPTISM = "Baptism"
	ACTIVITY_DEDICATION = "Dedication"
	ACTIVITY_WEDDING = "Wedding"
	ACTIVITY_ALL = "All"

	ACTIVITY_CHOICES = (
		(ACTIVITY_ALL, ACTIVITY_ALL),
		(ACTIVITY_BAPTISM, ACTIVITY_BAPTISM),
		(ACTIVITY_DEDICATION, ACTIVITY_DEDICATION),
		(ACTIVITY_WEDDING, ACTIVITY_WEDDING),
	)

	date = models.DateField()
	reason = models.CharField(max_length=200, blank=True)
	activity_type = models.CharField(max_length=20, choices=ACTIVITY_CHOICES, default=ACTIVITY_ALL)

	class Meta:
		ordering = ["date"]
		unique_together = ["date", "activity_type"]

	def __str__(self):
		prefix = f"[{self.activity_type}] " if self.activity_type != self.ACTIVITY_ALL else ""
		return f"{prefix}{self.date} - {self.reason or 'Blackout'}"


class AvailableSlot(UUIDTimestampModel):
	"""Available date/time slots for sacraments"""
	ACTIVITY_BAPTISM = "Baptism"
	ACTIVITY_DEDICATION = "Dedication"
	ACTIVITY_WEDDING = "Wedding"
	
	ACTIVITY_CHOICES = (
		(ACTIVITY_BAPTISM, ACTIVITY_BAPTISM),
		(ACTIVITY_DEDICATION, ACTIVITY_DEDICATION),
		(ACTIVITY_WEDDING, ACTIVITY_WEDDING),
	)
	
	activity_type = models.CharField(max_length=20, choices=ACTIVITY_CHOICES)
	date = models.DateField()
	time = models.TimeField(null=True, blank=True)  # For weddings: 12:00, 14:00, 16:00
	is_available = models.BooleanField(default=True)
	
	class Meta:
		ordering = ["date", "time"]
		unique_together = ["activity_type", "date", "time"]
	
	def __str__(self):
		if self.time:
			return f"{self.activity_type} - {self.date} at {self.time.strftime('%H:%M')}"
		return f"{self.activity_type} - {self.date}"


class ServiceRequestConfig(UUIDTimestampModel):
	"""Controls whether members can submit requests for each sacrament."""
	ACTIVITY_CHOICES = AvailableSlot.ACTIVITY_CHOICES

	activity_type = models.CharField(max_length=20, choices=ACTIVITY_CHOICES, unique=True)
	is_open = models.BooleanField(default=True)

	class Meta:
		ordering = ["activity_type"]

	def __str__(self):
		return f"{self.activity_type}: {'Open' if self.is_open else 'Closed'}"


class Baptism(OfficiantReplyMixin, ProtectedSacramentModel):
	SERVICE_DATE_FIELD = "baptism_date"
	MINIMUM_AGE = 12  # Baptism is for people 12 years old or older.

	person = models.OneToOneField(Person, on_delete=models.PROTECT, related_name="baptism")
	available_slot = models.ForeignKey(AvailableSlot, on_delete=models.SET_NULL, null=True, blank=True, related_name="baptisms")
	request_date = models.DateField(default=timezone.localdate)
	status = models.CharField(max_length=20, choices=SacramentStatus.CHOICES, default=SacramentStatus.PENDING)
	baptism_date = models.DateField(null=True, blank=True)
	officiant = models.CharField(max_length=120, blank=True)
	officiant_obj = models.ForeignKey(
		Officiant, on_delete=models.SET_NULL, null=True, blank=True, related_name="baptisms",
	)
	officiant_confirmed_at = models.DateTimeField(null=True, blank=True)  # when the officiant accepted
	held_confirmed_at = models.DateTimeField(null=True, blank=True)  # when the officiant confirmed it took place
	held_note = models.TextField(blank=True)  # the officiant's note on the service
	location = models.CharField(max_length=200, blank=True)
	witnesses = models.TextField(blank=True, help_text="Witnesses / sponsors, one per line.")
	preparation_completed = models.BooleanField(default=False)
	register_number = models.CharField(max_length=30, unique=True, null=True, blank=True)
	admin_comment = models.TextField(blank=True)
	certificate_generated = models.BooleanField(default=False)

	class Meta:
		ordering = ["-created_at"]

	def __str__(self):
		return f"Baptism - {self.person}"

	@property
	def officiant_display(self):
		"""Current officiant name; follows the officiant record if it is renamed."""
		return str(self.officiant_obj) if self.officiant_obj else self.officiant

	def _next_register_number(self):
		year = (self.baptism_date or timezone.localdate()).year
		return issue_register_number(f"BAP-{year}-", Baptism)

	def save(self, *args, **kwargs):
		# Sync baptism_date from available_slot
		if self.available_slot:
			self.baptism_date = self.available_slot.date
		# A completed baptism gets a permanent entry in the baptism register.
		if self.status == SacramentStatus.COMPLETED and not self.register_number:
			self.register_number = self._next_register_number()
			if kwargs.get("update_fields") is not None:
				kwargs["update_fields"] = list(kwargs["update_fields"]) + ["register_number"]
		super().save(*args, **kwargs)

	def delete(self, *args, **kwargs):
		# Anything not yet completed can be deleted (e.g. entered by mistake); completed ones are register entries.
		if self.status not in SacramentStatus.FINAL:
			from django.db.models import Model as BaseModel
			return BaseModel.delete(self, *args, **kwargs)
		raise ValidationError("A completed baptism is a permanent register entry and cannot be deleted.")


class BaptismStatusHistory(UUIDTimestampModel):
	"""One row per action taken on a baptism, so notes and decisions are never overwritten."""
	baptism = models.ForeignKey(Baptism, on_delete=models.CASCADE, related_name="history")
	actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
	action = models.CharField(max_length=30)
	from_status = models.CharField(max_length=20, blank=True)
	to_status = models.CharField(max_length=20, blank=True)
	comment = models.TextField(blank=True)

	class Meta:
		ordering = ["-created_at"]

	def __str__(self):
		return f"{self.baptism} - {self.action}"

	@property
	def action_label(self):
		return self.action.replace("_", " ").capitalize()

	@classmethod
	def record(cls, baptism, actor, action, from_status, comment=""):
		return cls.objects.create(
			baptism=baptism,
			actor=actor if getattr(actor, "is_authenticated", False) else None,
			action=action,
			from_status=from_status or "",
			to_status=baptism.status,
			comment=comment,
		)


class BabyDedication(OfficiantReplyMixin, ProtectedSacramentModel):
	"""
	A child dedicated to God before the congregation. The church sets the date.
	Lifecycle: Pending -> Approved -> Scheduled -> Completed, or Rejected / Cancelled.
	A dedication normally names both parents; a single parent is allowed when a reason is given.
	"""
	SERVICE_DATE_FIELD = "dedication_date"
	MAX_CHILD_AGE = 4  # Children are dedicated at 4 years old or younger.

	child = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="child_dedications")
	father = models.ForeignKey(Person, on_delete=models.PROTECT, null=True, blank=True, related_name="father_dedications")
	mother = models.ForeignKey(Person, on_delete=models.PROTECT, null=True, blank=True, related_name="mother_dedications")
	requested_by = models.ForeignKey(
		Person, on_delete=models.SET_NULL, null=True, blank=True, related_name="requested_dedications",
	)
	single_parent_reason = models.TextField(blank=True)
	available_slot = models.ForeignKey(AvailableSlot, on_delete=models.SET_NULL, null=True, blank=True, related_name="dedications")
	scripture_reference = models.CharField(max_length=120, blank=True)
	scripture_text = models.TextField(blank=True)
	request_date = models.DateField(default=timezone.localdate)
	status = models.CharField(max_length=20, choices=SacramentStatus.CHOICES, default=SacramentStatus.PENDING)
	dedication_date = models.DateField(null=True, blank=True)
	officiant = models.CharField(max_length=120, blank=True)
	officiant_obj = models.ForeignKey(
		Officiant, on_delete=models.SET_NULL, null=True, blank=True, related_name="dedications",
	)
	officiant_confirmed_at = models.DateTimeField(null=True, blank=True)  # when the officiant accepted
	held_confirmed_at = models.DateTimeField(null=True, blank=True)  # when the officiant confirmed it took place
	held_note = models.TextField(blank=True)  # the officiant's note on the service
	register_number = models.CharField(max_length=20, unique=True, null=True, blank=True)
	admin_comment = models.TextField(blank=True)
	certificate_generated = models.BooleanField(default=False)

	class Meta:
		ordering = ["-created_at"]

	def __str__(self):
		return f"Dedication - {self.child}"

	@property
	def officiant_display(self):
		return str(self.officiant_obj) if self.officiant_obj else self.officiant

	@property
	def parents(self):
		return [p for p in (self.father, self.mother) if p is not None]

	@property
	def is_single_parent(self):
		return len(self.parents) == 1

	def _next_register_number(self):
		year = (self.dedication_date or timezone.localdate()).year
		return issue_register_number(f"DED-{year}-", BabyDedication)

	def save(self, *args, **kwargs):
		# The church sets the date when scheduling; it is not overwritten from the slot here.
		if self.status == SacramentStatus.COMPLETED and not self.register_number:
			self.register_number = self._next_register_number()
			if kwargs.get("update_fields") is not None:
				kwargs["update_fields"] = list(kwargs["update_fields"]) + ["register_number"]
		super().save(*args, **kwargs)

	def delete(self, *args, **kwargs):
		# Anything not yet completed can be deleted (e.g. entered by mistake); completed ones are register entries.
		if self.status not in SacramentStatus.FINAL:
			from django.db.models import Model as BaseModel
			return BaseModel.delete(self, *args, **kwargs)
		raise ValidationError("A completed dedication is a permanent register entry and cannot be deleted.")


class DedicationStatusHistory(UUIDTimestampModel):
	"""One row per action taken on a dedication, so notes and decisions are never overwritten."""
	dedication = models.ForeignKey(BabyDedication, on_delete=models.CASCADE, related_name="history")
	actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
	action = models.CharField(max_length=30)
	from_status = models.CharField(max_length=20, blank=True)
	to_status = models.CharField(max_length=20, blank=True)
	comment = models.TextField(blank=True)

	class Meta:
		ordering = ["-created_at"]

	def __str__(self):
		return f"{self.dedication} - {self.action}"

	@property
	def action_label(self):
		return self.action.replace("_", " ").capitalize()

	@classmethod
	def record(cls, dedication, actor, action, from_status, comment=""):
		return cls.objects.create(
			dedication=dedication,
			actor=actor if getattr(actor, "is_authenticated", False) else None,
			action=action,
			from_status=from_status or "",
			to_status=dedication.status,
			comment=comment,
		)


class Wedding(OfficiantReplyMixin, ProtectedSacramentModel):
	"""
	A church wedding. Created when a member's WeddingRequest is approved, or directly by an admin.
	Lifecycle: Approved -> Scheduled -> Married, or Cancelled. A marriage can later be resolved
	(divorced / annulled), which ends it without changing its history.
	"""
	OFFICIANT_REPLY_STATUSES = (SacramentStatus.APPROVED, SacramentStatus.SCHEDULED)
	SERVICE_DATE_FIELD = "wedding_date"
	RESOLUTION_DIVORCED = "Divorced"
	RESOLUTION_ANNULLED = "Annulled"
	RESOLUTION_CHOICES = (
		(RESOLUTION_DIVORCED, RESOLUTION_DIVORCED),
		(RESOLUTION_ANNULLED, RESOLUTION_ANNULLED),
	)
	MINIMUM_AGE = 21  # Legal minimum age for marriage in Rwanda.

	groom = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="groom_weddings")
	bride = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="bride_weddings")
	wedding_request = models.OneToOneField(
		"WeddingRequest", on_delete=models.SET_NULL, null=True, blank=True, related_name="wedding",
	)
	groom_church_name = models.CharField(max_length=200, blank=True)
	bride_church_name = models.CharField(max_length=200, blank=True)
	available_slot = models.ForeignKey(AvailableSlot, on_delete=models.SET_NULL, null=True, blank=True, related_name="weddings")
	wedding_date = models.DateField(null=True, blank=True)
	wedding_time = models.TimeField(null=True, blank=True)
	officiant = models.CharField(max_length=120, blank=True)
	officiant_obj = models.ForeignKey(
		Officiant, on_delete=models.SET_NULL, null=True, blank=True, related_name="weddings",
	)
	officiant_confirmed_at = models.DateTimeField(null=True, blank=True)  # when the officiant accepted
	held_confirmed_at = models.DateTimeField(null=True, blank=True)  # when the officiant confirmed it took place
	held_note = models.TextField(blank=True)  # the officiant's note on the service
	witnesses = models.TextField(blank=True, help_text="Witnesses, one per line.")
	counselling_completed = models.BooleanField(default=False)
	counselling_pastor = models.ForeignKey(
		Officiant, on_delete=models.SET_NULL, null=True, blank=True, related_name="counselling_weddings",
	)
	civil_marriage_date = models.DateField(null=True, blank=True)
	civil_marriage_certificate = models.FileField(upload_to="civil_marriage_certificates/", blank=True)
	register_number = models.CharField(max_length=30, unique=True, null=True, blank=True)
	couple_photo = models.ImageField(upload_to="wedding_photos/", blank=True, verbose_name="Couple Photo")
	groom_health_document = models.FileField(upload_to="wedding_health_documents/", blank=True)
	bride_health_document = models.FileField(upload_to="wedding_health_documents/", blank=True)
	status = models.CharField(max_length=20, choices=SacramentStatus.CHOICES, default=SacramentStatus.SCHEDULED)
	marriage_resolution = models.CharField(max_length=20, choices=RESOLUTION_CHOICES, blank=True)
	resolution_date = models.DateField(null=True, blank=True)
	certificate_generated = models.BooleanField(default=False)
	admin_comment = models.TextField(blank=True)

	class Meta:
		ordering = ["-wedding_date"]

	def __str__(self):
		return f"Wedding - {self.groom} & {self.bride}"

	@property
	def officiant_display(self):
		"""Current officiant name; follows the officiant record if it is renamed."""
		return str(self.officiant_obj) if self.officiant_obj else self.officiant

	@property
	def is_active_marriage(self):
		return self.status == SacramentStatus.MARRIED and not self.marriage_resolution

	@property
	def civil_marriage_recorded(self):
		return bool(self.civil_marriage_date and self.civil_marriage_certificate)

	def _next_register_number(self):
		year = (self.wedding_date or timezone.localdate()).year
		return issue_register_number(f"MAR-{year}-", Wedding)

	def save(self, *args, **kwargs):
		# The date is set explicitly when scheduling; it is not overwritten from the slot here.
		if self.status == SacramentStatus.MARRIED and not self.register_number:
			self.register_number = self._next_register_number()
			if kwargs.get("update_fields") is not None:
				kwargs["update_fields"] = list(kwargs["update_fields"]) + ["register_number"]
		super().save(*args, **kwargs)

	def delete(self, *args, **kwargs):
		# Anything not yet completed can be deleted (e.g. entered by mistake); completed ones are register entries.
		if self.status not in SacramentStatus.FINAL:
			from django.db.models import Model as BaseModel
			return BaseModel.delete(self, *args, **kwargs)
		raise ValidationError("A married wedding is a permanent register entry and cannot be deleted.")


class WeddingStatusHistory(UUIDTimestampModel):
	"""One row per action taken on a wedding, so notes and decisions are never overwritten."""
	wedding = models.ForeignKey(Wedding, on_delete=models.CASCADE, related_name="history")
	actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
	action = models.CharField(max_length=30)
	from_status = models.CharField(max_length=20, blank=True)
	to_status = models.CharField(max_length=20, blank=True)
	comment = models.TextField(blank=True)

	class Meta:
		ordering = ["-created_at"]

	def __str__(self):
		return f"{self.wedding} - {self.action}"

	@property
	def action_label(self):
		return self.action.replace("_", " ").capitalize()

	@classmethod
	def record(cls, wedding, actor, action, from_status, comment=""):
		return cls.objects.create(
			wedding=wedding,
			actor=actor if getattr(actor, "is_authenticated", False) else None,
			action=action,
			from_status=from_status or "",
			to_status=wedding.status,
			comment=comment,
		)


class CounsellingSession(UUIDTimestampModel):
	"""One pre-marital counselling session, booked and recorded by the counselling pastor."""
	SCHEDULED = "Scheduled"
	HELD = "Held"
	MISSED = "Missed"
	CANCELLED = "Cancelled"
	STATUS_CHOICES = ((SCHEDULED, SCHEDULED), (HELD, HELD), (MISSED, MISSED), (CANCELLED, CANCELLED))

	wedding = models.ForeignKey(Wedding, on_delete=models.CASCADE, related_name="counselling_sessions")
	officiant = models.ForeignKey(
		Officiant, on_delete=models.SET_NULL, null=True, blank=True, related_name="counselling_sessions",
	)
	date = models.DateField()
	time = models.TimeField(null=True, blank=True)
	location = models.CharField(max_length=200, blank=True)
	topic = models.CharField(max_length=200, blank=True)
	status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=SCHEDULED)
	groom_attended = models.BooleanField(default=False)
	bride_attended = models.BooleanField(default=False)
	notes = models.TextField(blank=True)  # Private to the counselling pastor.
	started_at = models.DateTimeField(null=True, blank=True)  # when the pastor opened the session

	class Meta:
		ordering = ["date", "time"]

	def __str__(self):
		return f"Counselling for {self.wedding.groom} & {self.wedding.bride} on {self.date}"

	@property
	def both_attended(self):
		return self.status == self.HELD and self.groom_attended and self.bride_attended


def active_marriage_for(person):
	"""The person's current marriage recorded in this church, if any."""
	if person is None or person._state.adding:
		return None
	return (
		Wedding.objects.filter(
			models.Q(groom=person) | models.Q(bride=person),
			status=SacramentStatus.MARRIED,
			marriage_resolution="",
		)
		.order_by("-wedding_date")
		.first()
	)


def is_married(person):
	"""True if the person has an active marriage here, or is recorded as married elsewhere."""
	if person is None:
		return False
	return person.marital_status == "Married" or active_marriage_for(person) is not None


def age_on(person, day):
	"""Age in whole years on `day`; None when the date of birth is not recorded."""
	dob = person.date_of_birth
	if dob is None:
		return None
	return day.year - dob.year - ((day.month, day.day) < (dob.month, dob.day))


class WeddingRequest(ProtectedSacramentModel):
	"""
	The application/request submitted by a member. Legacy partner-consent
	fields remain for compatibility with existing request records.
	"""
	submitter = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="submitted_wedding_requests")
	partner = models.ForeignKey(
		Person, on_delete=models.PROTECT, related_name="partner_wedding_requests",
		null=True, blank=True,
	)
	partner_consented = models.BooleanField(default=False)
	partner_consented_at = models.DateTimeField(null=True, blank=True)
	partner_invite_code = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
	partner_is_member = models.BooleanField(default=False)
	partner_non_member_data = models.JSONField(default=dict, blank=True)
	partner_gender_expected = models.CharField(max_length=10, blank=True)
	available_slot = models.ForeignKey(
		AvailableSlot, on_delete=models.SET_NULL, null=True, blank=True, related_name="wedding_requests",
	)
	couple_photo = models.ImageField(upload_to="wedding_photos/", blank=True, verbose_name="Couple Photo")
	submitter_role = models.CharField(max_length=10, choices=[("groom", "Groom"), ("bride", "Bride")])
	submitter_health_document = models.FileField(upload_to="wedding_health_documents/", blank=True)
	partner_health_document = models.FileField(upload_to="wedding_health_documents/", blank=True)
	status = models.CharField(max_length=20, choices=SacramentStatus.CHOICES, default=SacramentStatus.PENDING)
	admin_comment = models.TextField(blank=True)

	VALID_TRANSITIONS = {
		SacramentStatus.PENDING: [SacramentStatus.APPROVED, SacramentStatus.REJECTED, SacramentStatus.CANCELLED],
		SacramentStatus.APPROVED: [SacramentStatus.REJECTED],
		SacramentStatus.REJECTED: [SacramentStatus.PENDING],
		SacramentStatus.CANCELLED: [SacramentStatus.PENDING],
	}

	class Meta:
		ordering = ["-created_at"]

	def __str__(self):
		return f"Wedding Request - {self.submitter} & {self.partner or '(pending partner)'}"

	def transition_to(self, new_status):
		allowed = self.VALID_TRANSITIONS.get(self.status, [])
		if new_status not in allowed:
			raise ValidationError(
				f"Cannot transition WeddingRequest from {self.status} to {new_status}."
			)
		self.status = new_status
		self.save()

	def clean(self):
		super().clean()
		if self.partner and self.partner_id == self.submitter_id:
			raise ValidationError("Submitter and partner must be different people.")

	def delete(self, *args, **kwargs):
		# A request is never a register entry; an approved one is protected while its wedding exists (see deletion service).
		from django.db.models import Model as _BaseModel
		return _BaseModel.delete(self, *args, **kwargs)

	def save(self, *args, **kwargs):
		self.full_clean()
		super().save(*args, **kwargs)


class Certificate(ProtectedSacramentModel):
	BAPTISM = "Baptism"
	DEDICATION = "Dedication"
	WEDDING = "Wedding"
	SERVICE_CHOICES = ((BAPTISM, BAPTISM), (DEDICATION, DEDICATION), (WEDDING, WEDDING))

	certificate_number = models.CharField(max_length=40, unique=True)
	service_type = models.CharField(max_length=20, choices=SERVICE_CHOICES)
	content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT)
	object_id = models.UUIDField()
	linked_object = GenericForeignKey("content_type", "object_id")
	issued_date = models.DateField(default=timezone.localdate)
	design_template = models.CharField(max_length=60)
	qr_code_image = models.ImageField(upload_to="qr_codes/", blank=True)
	certificate_file = models.FileField(upload_to="certificates/", blank=True)
	is_valid = models.BooleanField(default=True)
	revoked_reason = models.TextField(blank=True)

	class Meta:
		ordering = ["-issued_date", "-created_at"]

	def save(self, *args, **kwargs):
		if not self.certificate_number:
			self.certificate_number = f"CHR-{timezone.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"
		super().save(*args, **kwargs)

	def __str__(self):
		return self.certificate_number


_override_delete = contextvars.ContextVar("override_delete", default=False)


@contextlib.contextmanager
def administrator_override_delete():
	"""Lets the delete review's system-administrator override remove a protected record. Nothing else uses it."""
	token = _override_delete.set(True)
	try:
		yield
	finally:
		_override_delete.reset(token)


@receiver(pre_delete, sender=Baptism)
@receiver(pre_delete, sender=BabyDedication)
@receiver(pre_delete, sender=Wedding)
@receiver(pre_delete, sender=WeddingRequest)
@receiver(pre_delete, sender=Certificate)
def prevent_sacrament_delete(sender, instance, **kwargs):
	if _override_delete.get():
		return
	if sender is WeddingRequest:
		return
	# Records not yet completed are not register entries yet, so a mistake can be removed.
	if sender in (Baptism, BabyDedication, Wedding) and instance.status not in SacramentStatus.FINAL:
		return
	raise ValidationError("Historical sacramental records cannot be deleted.")


class ActivityLog(UUIDTimestampModel):
	CAT_AUTH = "auth"
	CAT_MEMBER = "member"
	CAT_BAPTISM = "baptism"
	CAT_DEDICATION = "dedication"
	CAT_WEDDING = "wedding"
	CAT_CERTIFICATE = "certificate"
	CAT_SYSTEM = "system"

	CATEGORY_CHOICES = [
		(CAT_AUTH, "Login / Auth"),
		(CAT_MEMBER, "Members"),
		(CAT_BAPTISM, "Baptism"),
		(CAT_DEDICATION, "Dedication"),
		(CAT_WEDDING, "Wedding"),
		(CAT_CERTIFICATE, "Certificates"),
		(CAT_SYSTEM, "System"),
	]

	actor = models.ForeignKey(
		User, null=True, blank=True, on_delete=models.SET_NULL, related_name="activity_logs"
	)
	action = models.CharField(max_length=40)
	category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default=CAT_SYSTEM)
	description = models.CharField(max_length=400)
	is_read = models.BooleanField(default=False)
	# Who is told about it in the bell and on the Notifications page. Everything stays in the activity log.
	AUDIENCE_OFFICE = "office"  # every staff account: what members and pastors did, deletions, revocations
	AUDIENCE_SYSTEM = "system"  # system administrators only: backups, staff accounts, roles, staff passwords
	AUDIENCE_LOG = "log"        # nobody: routine office work, kept as history
	AUDIENCE_CHOICES = [
		(AUDIENCE_OFFICE, "Church office"),
		(AUDIENCE_SYSTEM, "System administrators"),
		(AUDIENCE_LOG, "Activity log only"),
	]
	audience = models.CharField(max_length=10, choices=AUDIENCE_CHOICES, default=AUDIENCE_LOG, db_index=True)

	class Meta:
		ordering = ["-created_at"]

	def __str__(self):
		return self.description

	@classmethod
	def notifications_for(cls, user):
		"""What this staff member is told about: never their own actions, system items only for system admins."""
		audiences = [cls.AUDIENCE_OFFICE, cls.AUDIENCE_SYSTEM] if user.is_superuser else [cls.AUDIENCE_OFFICE]
		return cls.objects.filter(audience__in=audiences).exclude(actor=user)

	@classmethod
	def activity_for(cls, user):
		"""The full history this staff member may read."""
		return cls.objects.all() if user.is_superuser else cls.objects.exclude(audience=cls.AUDIENCE_SYSTEM)

	@classmethod
	def audience_for(cls, actor, action):
		"""The default audience: what members and pastors do, and any deletion or revocation, is worth telling."""
		if action in ("delete", "revoke"):
			return cls.AUDIENCE_OFFICE
		if actor is None or not actor.is_staff:
			return cls.AUDIENCE_OFFICE
		return cls.AUDIENCE_LOG

	@staticmethod
	def account_audience(user):
		"""Changes to a staff or superuser login are for system administrators; member and pastor logins are routine."""
		return ActivityLog.AUDIENCE_SYSTEM if user is not None and (user.is_staff or user.is_superuser) else ActivityLog.AUDIENCE_LOG


class MemberNotification(UUIDTimestampModel):
	CAT_BAPTISM = "baptism"
	CAT_DEDICATION = "dedication"
	CAT_WEDDING = "wedding"
	CAT_SYSTEM = "system"

	CATEGORY_CHOICES = [
		(CAT_BAPTISM, "Baptism"),
		(CAT_DEDICATION, "Dedication"),
		(CAT_WEDDING, "Wedding"),
		(CAT_SYSTEM, "System"),
	]

	user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="member_notifications")
	category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default=CAT_SYSTEM)
	message = models.CharField(max_length=500)
	is_read = models.BooleanField(default=False)

	class Meta:
		ordering = ["-created_at"]

	def __str__(self):
		return self.message


class DeletedRecord(UUIDTimestampModel):
	"""Permanent log of every record removed through the delete review page."""
	record_type = models.CharField(max_length=40)
	record_id = models.CharField(max_length=64)
	record_label = models.CharField(max_length=300)
	reason = models.TextField()
	snapshot = models.JSONField(default=dict, blank=True)
	deleted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

	class Meta:
		ordering = ["-created_at"]

	def __str__(self):
		return f"{self.record_type}: {self.record_label}"


class LoginEvent(UUIDTimestampModel):
	"""Every sign-in attempt, kept for the system dashboard (not shown in the staff notification bell)."""

	user = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="login_events")
	username = models.CharField(max_length=150, blank=True)
	succeeded = models.BooleanField(default=True)
	ip_address = models.GenericIPAddressField(null=True, blank=True)

	KEEP_DAYS = 180

	class Meta:
		ordering = ["-created_at"]
		indexes = [models.Index(fields=["created_at"]), models.Index(fields=["succeeded", "created_at"])]

	def __str__(self):
		return f"{self.username} {'signed in' if self.succeeded else 'failed'} at {self.created_at:%Y-%m-%d %H:%M}"
