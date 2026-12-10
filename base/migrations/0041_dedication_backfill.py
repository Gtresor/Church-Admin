from django.db import migrations


def _officiant_label(officiant):
	return f"{officiant.title} {officiant.name}".strip().lower()


def backfill(apps, schema_editor):
	BabyDedication = apps.get_model("base", "BabyDedication")
	Officiant = apps.get_model("base", "Officiant")

	# 1. Link the free-text officiant name to the officiant record.
	officiants = list(Officiant.objects.all())
	for dedication in BabyDedication.objects.filter(officiant_obj__isnull=True).exclude(officiant=""):
		label = dedication.officiant.strip().lower()
		match = next(
			(o for o in officiants if label in {_officiant_label(o), o.name.strip().lower()}),
			None,
		)
		if match:
			dedication.officiant_obj = match
			dedication.save(update_fields=["officiant_obj"])

	# 2. Register numbers for dedications that are already completed, in date order.
	counters = {}
	completed = BabyDedication.objects.filter(status="Completed", register_number__isnull=True).order_by(
		"dedication_date", "created_at"
	)
	for dedication in completed:
		year = (dedication.dedication_date or dedication.created_at.date()).year
		counters[year] = counters.get(year, 0) + 1
		dedication.register_number = f"DED-{year}-{counters[year]:04d}"
		dedication.save(update_fields=["register_number"])

	# 3. The church now sets the date. A date a member picked on a request that has not
	#    been scheduled yet was only a preference, so it is cleared.
	BabyDedication.objects.filter(status__in=["Pending", "Approved"]).update(available_slot=None, dedication_date=None)


class Migration(migrations.Migration):

	dependencies = [
		("base", "0040_dedication_rework"),
	]

	operations = [
		migrations.RunPython(backfill, migrations.RunPython.noop),
	]
