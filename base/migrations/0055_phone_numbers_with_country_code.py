"""Store every phone number in one form, with its country code: 0788 123 456 -> +250788123456."""
from django.db import migrations

import phonenumbers


def _stored(raw):
	text = (raw or "").strip()
	if not text:
		return text
	if text.startswith("00"):
		text = "+" + text[2:]
	try:
		number = phonenumbers.parse(text, "RW")
	except phonenumbers.NumberParseException:
		return raw  # not a number we can read: left as it is for the office to correct
	if not phonenumbers.is_valid_number(number):
		return raw
	return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def forwards(apps, schema_editor):
	for model_name, fields in (("Person", ("phone", "emergency_contact_phone")), ("Officiant", ("phone",))):
		Model = apps.get_model("base", model_name)
		for record in Model.objects.all():
			changed = {f: _stored(getattr(record, f)) for f in fields if _stored(getattr(record, f)) != getattr(record, f)}
			if changed:
				Model.objects.filter(pk=record.pk).update(**changed)
	WeddingRequest = apps.get_model("base", "WeddingRequest")
	for wrequest in WeddingRequest.objects.exclude(partner_non_member_data={}):
		data = dict(wrequest.partner_non_member_data or {})
		if data.get("phone") and _stored(data["phone"]) != data["phone"]:
			data["phone"] = _stored(data["phone"])
			WeddingRequest.objects.filter(pk=wrequest.pk).update(partner_non_member_data=data)


class Migration(migrations.Migration):

	dependencies = [
		("base", "0054_civil_marriage_certificate"),
	]

	operations = [
		migrations.RunPython(forwards, migrations.RunPython.noop),
	]
