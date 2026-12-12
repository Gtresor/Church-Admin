from django.contrib import admin
from django.utils.html import format_html
from .models import (
	AdminProfile, AvailableSlot, BabyDedication, Baptism, BlackoutDate, Certificate, CounsellingSession, MemberAccount, Officiant,
	OfficiantUnavailability, Person, Wedding, WeddingRequest,
)


class NoDeleteAdmin(admin.ModelAdmin):
	"""Church records are deleted only through the app's delete review, so each deletion keeps a copy and a reason."""

	def has_delete_permission(self, request, obj=None):
		return False


@admin.register(Person)
class PersonAdmin(NoDeleteAdmin):
	list_display = ("first_name", "last_name", "gender", "is_member", "is_active")
	list_filter = ("gender", "is_member", "is_active")
	search_fields = ("first_name", "last_name", "email", "phone")


@admin.register(MemberAccount)
class MemberAccountAdmin(NoDeleteAdmin):
	list_display = ("user", "person", "created_at")
	search_fields = ("user__username", "person__first_name", "person__last_name")


@admin.register(AdminProfile)
class AdminProfileAdmin(admin.ModelAdmin):
	list_display = ("user", "created_at")
	search_fields = ("user__username", "user__email")


@admin.register(Officiant)
class OfficiantAdmin(NoDeleteAdmin):
	list_display = ("name", "title", "is_active")
	list_filter = ("is_active",)
	search_fields = ("name", "title")


@admin.register(BlackoutDate)
class BlackoutDateAdmin(admin.ModelAdmin):
	list_display = ("date", "reason", "activity_type")
	list_filter = ("activity_type", "date")
	search_fields = ("reason",)
	ordering = ("-date",)


@admin.register(AvailableSlot)
class AvailableSlotAdmin(admin.ModelAdmin):
	list_display = ("activity_type", "date", "time", "is_available")
	list_filter = ("activity_type", "date", "is_available")
	search_fields = ("activity_type", "date")
	ordering = ("-date", "time")


@admin.register(Baptism)
class BaptismAdmin(NoDeleteAdmin):
	list_display = ("person", "status", "available_slot", "baptism_date", "certificate_generated")
	list_filter = ("status", "certificate_generated")
	search_fields = ("person__first_name", "person__last_name", "officiant")
	readonly_fields = ("baptism_date",)
	fieldsets = (
		("Personal Details", {"fields": ("person",)}),
		("Scheduling", {"fields": ("available_slot",)}),
		("Status", {"fields": ("status", "baptism_date", "officiant", "admin_comment")}),
		("Certificate", {"fields": ("certificate_generated",)}),
	)


@admin.register(BabyDedication)
class BabyDedicationAdmin(NoDeleteAdmin):
	list_display = ("child", "father", "mother", "status", "available_slot", "dedication_date", "certificate_generated")
	list_filter = ("status", "certificate_generated")
	search_fields = (
		"child__first_name",
		"child__last_name",
		"father__first_name",
		"mother__first_name",
	)
	readonly_fields = ("dedication_date",)
	fieldsets = (
		("People", {"fields": ("child", "father", "mother")}),
		("Scripture", {"fields": ("scripture_reference", "scripture_text")}),
		("Scheduling", {"fields": ("available_slot",)}),
		("Status", {"fields": ("status", "dedication_date", "officiant", "admin_comment")}),
		("Certificate", {"fields": ("certificate_generated",)}),
	)


@admin.register(Wedding)
class WeddingAdmin(NoDeleteAdmin):
	list_display = ("groom", "bride", "status", "available_slot", "wedding_date", "certificate_generated")
	list_filter = ("status", "certificate_generated")
	search_fields = ("groom__first_name", "bride__first_name", "officiant")
	# Removed readonly_fields to make all fields editable
	fieldsets = (
		("People", {"fields": ("groom", "bride")}),
		("Church Names", {"fields": ("groom_church_name", "bride_church_name")}),
		("Scheduling", {"fields": ("available_slot", "wedding_date")}),
		("Status", {"fields": ("status", "officiant", "marriage_resolution", "admin_comment")}),
		("Health Documents", {"fields": ("groom_health_document", "bride_health_document")}),
		("Certificate", {"fields": ("certificate_generated",)}),
	)


@admin.register(Certificate)
class CertificateAdmin(NoDeleteAdmin):
	list_display = ("certificate_number", "service_type", "issued_date", "is_valid")
	list_filter = ("service_type", "is_valid")
	search_fields = ("certificate_number",)


class ReadOnlyAdmin(admin.ModelAdmin):
	"""View-only: these records change only through the app, which enforces consent, counselling and availability rules."""

	def has_add_permission(self, request):
		return False

	def has_change_permission(self, request, obj=None):
		return False

	def has_delete_permission(self, request, obj=None):
		return False


@admin.register(WeddingRequest)
class WeddingRequestAdmin(ReadOnlyAdmin):
	list_display = ("submitter", "partner", "submitter_role", "partner_consented", "status", "created_at")
	list_filter = ("status", "partner_consented")
	search_fields = ("submitter__first_name", "submitter__last_name", "partner__first_name", "partner__last_name")


@admin.register(CounsellingSession)
class CounsellingSessionAdmin(ReadOnlyAdmin):
	list_display = ("wedding", "date", "time", "topic", "status", "officiant")
	list_filter = ("status",)
	search_fields = ("topic", "officiant__name")


@admin.register(OfficiantUnavailability)
class OfficiantUnavailabilityAdmin(ReadOnlyAdmin):
	list_display = ("officiant", "start_date", "end_date", "reason")
	search_fields = ("officiant__name", "reason")
