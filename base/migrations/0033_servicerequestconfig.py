from django.db import migrations, models
import uuid


def create_initial_configs(apps, schema_editor):
    ServiceRequestConfig = apps.get_model("base", "ServiceRequestConfig")
    for activity_type in ("Baptism", "Dedication", "Wedding"):
        ServiceRequestConfig.objects.get_or_create(
            activity_type=activity_type,
            defaults={"is_open": True},
        )


class Migration(migrations.Migration):

    dependencies = [
        ("base", "0032_member_notification"),
    ]

    operations = [
        migrations.CreateModel(
            name="ServiceRequestConfig",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("activity_type", models.CharField(choices=[("Baptism", "Baptism"), ("Dedication", "Dedication"), ("Wedding", "Wedding")], max_length=20, unique=True)),
                ("is_open", models.BooleanField(default=True)),
            ],
            options={
                "ordering": ["activity_type"],
            },
        ),
        migrations.RunPython(create_initial_configs, migrations.RunPython.noop),
    ]
