from django.db import migrations

TITLES = {"pastor", "pst", "rev", "reverend", "bishop", "apostle", "evangelist", "elder", "deacon", "dr"}


def split_names(apps, schema_editor):
	"""Fill first/last name from the old single name, dropping a title typed into it ('Pst. Regis Ntwari')."""
	Officiant = apps.get_model("base", "Officiant")
	taken = {o.name.lower() for o in Officiant.objects.all()}
	for officiant in Officiant.objects.all():
		words = officiant.name.split()
		known = TITLES | {officiant.title.lower().rstrip(".")}
		while len(words) > 1 and words[0].lower().rstrip(".") in known:
			words.pop(0)
		first, last = (words[0], " ".join(words[1:])) if words else ("", "")
		cleaned = f"{first} {last}".strip()
		officiant.first_name, officiant.last_name = first, last
		if cleaned and cleaned.lower() != officiant.name.lower() and cleaned.lower() not in taken:
			taken.discard(officiant.name.lower())
			taken.add(cleaned.lower())
			officiant.name = cleaned
		officiant.save(update_fields=["first_name", "last_name", "name"])
		if officiant.user_id:
			User = apps.get_model("auth", "User")
			User.objects.filter(id=officiant.user_id).update(first_name=first[:150], last_name=last[:150])


class Migration(migrations.Migration):
	dependencies = [("base", "0045_officiant_profile")]
	operations = [migrations.RunPython(split_names, migrations.RunPython.noop)]
