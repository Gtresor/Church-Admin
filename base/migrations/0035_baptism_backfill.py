from django.db import migrations
from django.db.models import Q
from django.utils import timezone


def _officiant_label(officiant):
	return f"{officiant.title} {officiant.name}".strip().lower()


def backfill(apps, schema_editor):
	Baptism = apps.get_model("base", "Baptism")
	Officiant = apps.get_model("base", "Officiant")
	AvailableSlot = apps.get_model("base", "AvailableSlot")
	BlackoutDate = apps.get_model("base", "BlackoutDate")

	# 1. Link the free-text officiant name to the officiant record.
	officiants = list(Officiant.objects.all())
	for baptism in Baptism.objects.filter(officiant_obj__isnull=True).exclude(officiant=""):
		label = baptism.officiant.strip().lower()
		match = next(
			(o for o in officiants if label in {_officiant_label(o), o.name.strip().lower()}),
			None,
		)
		if match:
			baptism.officiant_obj = match
			baptism.save(update_fields=["officiant_obj"])

	# 2. Requests already past review were approved under the old rules.
	Baptism.objects.filter(status__in=["Approved", "Scheduled", "Completed"]).update(preparation_completed=True)

	# 3. Register numbers for baptisms that are already completed, in date order.
	counters = {}
	completed = Baptism.objects.filter(status="Completed", register_number__isnull=True).order_by("baptism_date", "created_at")
	for baptism in completed:
		year = (baptism.baptism_date or baptism.created_at.date()).year
		counters[year] = counters.get(year, 0) + 1
		baptism.register_number = f"BAP-{year}-{counters[year]:04d}"
		baptism.save(update_fields=["register_number"])

	# 4. Baptism dates are now unlimited: reopen future slots that were closed only
	#    because someone was scheduled on them (not ones closed by a blackout).
	today = timezone.localdate()
	for slot in AvailableSlot.objects.filter(activity_type="Baptism", is_available=False, date__gte=today):
		blacked_out = BlackoutDate.objects.filter(date=slot.date).filter(
			Q(activity_type="All") | Q(activity_type="Baptism")
		).exists()
		if not blacked_out and Baptism.objects.filter(available_slot=slot).exists():
			slot.is_available = True
			slot.save(update_fields=["is_available"])


class Migration(migrations.Migration):

	dependencies = [
		("base", "0034_baptism_details_history"),
	]

	operations = [
		migrations.RunPython(backfill, migrations.RunPython.noop),
	]
