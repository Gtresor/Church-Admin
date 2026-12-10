from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

	dependencies = [
		("base", "0046_officiant_name_split"),
	]

	operations = [
		migrations.AddField(
			model_name="babydedication",
			name="requested_by",
			field=models.ForeignKey(
				blank=True,
				null=True,
				on_delete=django.db.models.deletion.SET_NULL,
				related_name="requested_dedications",
				to="base.person",
			),
		),
	]
