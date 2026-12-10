from django.db import migrations


def clear_member_chosen_dates(apps, schema_editor):
	"""Members no longer choose a baptism date; only the church sets it when scheduling.
	Requests not yet scheduled drop any date a member picked under the old form."""
	Baptism = apps.get_model("base", "Baptism")
	Baptism.objects.filter(status__in=["Pending", "Approved"]).update(available_slot=None, baptism_date=None)


class Migration(migrations.Migration):

	dependencies = [
		("base", "0035_baptism_backfill"),
	]

	operations = [
		migrations.RunPython(clear_member_chosen_dates, migrations.RunPython.noop),
	]
