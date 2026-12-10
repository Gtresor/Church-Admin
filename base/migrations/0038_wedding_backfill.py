from django.db import migrations
from django.db.models import Q
from django.utils import timezone


def _full_name(person):
	return f"{person.first_name} {person.last_name}".strip()


def backfill(apps, schema_editor):
	Wedding = apps.get_model("base", "Wedding")
	WeddingRequest = apps.get_model("base", "WeddingRequest")
	Officiant = apps.get_model("base", "Officiant")
	Person = apps.get_model("base", "Person")

	# 1. Generating a certificate used to flip a married wedding to "Completed".
	#    For weddings, the end state is Married.
	Wedding.objects.filter(status="Completed").update(status="Married")

	# 2. Link each approved request to the wedding created from it.
	for wrequest in WeddingRequest.objects.filter(status="Approved", partner__isnull=False).order_by("created_at"):
		if wrequest.submitter_role == "groom":
			groom_id, bride_id = wrequest.submitter_id, wrequest.partner_id
		else:
			groom_id, bride_id = wrequest.partner_id, wrequest.submitter_id
		wedding = (
			Wedding.objects.filter(groom_id=groom_id, bride_id=bride_id, wedding_request__isnull=True)
			.order_by("created_at")
			.first()
		)
		if wedding:
			wedding.wedding_request = wrequest
			wedding.save(update_fields=["wedding_request"])

	# 3. Date/time from the slot, and the officiant record from the stored name.
	officiants = list(Officiant.objects.all())
	for wedding in Wedding.objects.all():
		fields = []
		if wedding.available_slot_id:
			slot = wedding.available_slot
			if wedding.wedding_time is None and slot.time:
				wedding.wedding_time = slot.time
				fields.append("wedding_time")
			if wedding.wedding_date is None:
				wedding.wedding_date = slot.date
				fields.append("wedding_date")
		if wedding.officiant and wedding.officiant_obj_id is None:
			label = wedding.officiant.strip().lower()
			match = next(
				(o for o in officiants if label in {f"{o.title} {o.name}".strip().lower(), o.name.strip().lower()}),
				None,
			)
			if match:
				wedding.officiant_obj = match
				fields.append("officiant_obj")
		if fields:
			wedding.save(update_fields=fields)

	# 4. Register numbers for marriages, in date order.
	counters = {}
	for wedding in Wedding.objects.filter(status="Married", register_number__isnull=True).order_by("wedding_date", "created_at"):
		year = (wedding.wedding_date or wedding.created_at.date()).year
		counters[year] = counters.get(year, 0) + 1
		wedding.register_number = f"MAR-{year}-{counters[year]:04d}"
		wedding.save(update_fields=["register_number"])

	# 5. Each person's marital status follows their marriage record.
	for wedding in Wedding.objects.filter(status="Married").select_related("groom", "bride"):
		pairs = ((wedding.groom, wedding.bride), (wedding.bride, wedding.groom))
		for person, spouse in pairs:
			if not wedding.marriage_resolution:
				if person.marital_status != "Married" or not person.spouse_name:
					Person.objects.filter(id=person.id).update(marital_status="Married", spouse_name=_full_name(spouse))
			elif person.marital_status == "Married" and person.spouse_name in ("", _full_name(spouse)):
				still_married = Wedding.objects.filter(
					Q(groom=person) | Q(bride=person), status="Married", marriage_resolution="",
				).exists()
				if not still_married:
					new_status = "Divorced" if wedding.marriage_resolution == "Divorced" else "Single"
					Person.objects.filter(id=person.id).update(marital_status=new_status, spouse_name="")

	# 6. A wedding slot holds one wedding: lock slots already booked by an upcoming wedding.
	today = timezone.localdate()
	booked = Wedding.objects.filter(
		status__in=["Approved", "Scheduled"], available_slot__isnull=False, available_slot__date__gte=today,
	).values_list("available_slot_id", flat=True)
	apps.get_model("base", "AvailableSlot").objects.filter(id__in=list(booked)).update(is_available=False)


class Migration(migrations.Migration):

	dependencies = [
		("base", "0037_wedding_rework"),
	]

	operations = [
		migrations.RunPython(backfill, migrations.RunPython.noop),
	]
