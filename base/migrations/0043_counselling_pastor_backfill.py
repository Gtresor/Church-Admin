from django.db import migrations
from django.db.models import F


def backfill(apps, schema_editor):
	Wedding = apps.get_model("base", "Wedding")
	# Open weddings: the officiating pastor also counsels the couple unless staff change it.
	Wedding.objects.filter(
		status__in=["Approved", "Scheduled"], counselling_pastor__isnull=True, officiant_obj__isnull=False,
	).update(counselling_pastor=F("officiant_obj"))


class Migration(migrations.Migration):

	dependencies = [
		("base", "0042_pastor_accounts"),
	]

	operations = [
		migrations.RunPython(backfill, migrations.RunPython.noop),
	]
