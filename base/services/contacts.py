"""
One phone number and one email address belong to one person in the whole system.

A phone number or email is "in use" when any person record, login account or officiant already holds it,
other than the one being saved. A person, their member login and their pastor profile count as one owner,
so a member's login may carry the same email as their person record.
Phone numbers are compared in their stored form, so 0788 123 456, +250788123456 and 250788123456 are the same number.
Emergency contact phones are not covered: one parent may be the emergency contact of several people.
"""
import re

from django.contrib.auth.models import User

from base.models import MemberAccount, Officiant, Person
from base.services.phones import parse_phone

PHONE_IN_USE = "This phone number is already used by someone else in the system."
EMAIL_IN_USE = "This email address is already used by someone else in the system."


def phone_key(value):
	"""The comparable form of a phone number: its stored form (+250788123456), or its digits when it is not valid."""
	stored, error = parse_phone(value)
	return re.sub(r"\D", "", value or "") if error else stored


class Owner:
	"""The records that make up one owner: a person, their login and their officiant profile."""

	def __init__(self, person=None, user=None, officiant=None):
		self.persons = {person.pk} if person is not None and person.pk else set()
		self.users = {user.pk} if user is not None and user.pk else set()
		self.officiants = {officiant.pk} if officiant is not None and officiant.pk else set()
		for _ in range(2):  # follow the links both ways: person <-> login <-> officiant
			if self.persons:
				self.users |= set(MemberAccount.objects.filter(person_id__in=self.persons).values_list("user_id", flat=True))
			if self.officiants:
				self.users |= set(
					Officiant.objects.filter(id__in=self.officiants, user__isnull=False).values_list("user_id", flat=True)
				)
			if self.users:
				self.persons |= set(MemberAccount.objects.filter(user_id__in=self.users).values_list("person_id", flat=True))
				self.officiants |= set(Officiant.objects.filter(user_id__in=self.users).values_list("id", flat=True))


def _owner(owner, person, user, officiant):
	return owner if owner is not None else Owner(person=person, user=user, officiant=officiant)


def phone_in_use(phone, person=None, user=None, officiant=None, owner=None):
	key = phone_key(phone)
	if not key:
		return False
	owner = _owner(owner, person, user, officiant)
	people = Person.objects.exclude(phone="").exclude(id__in=owner.persons).values_list("phone", flat=True)
	officiants = Officiant.objects.exclude(phone="").exclude(id__in=owner.officiants).values_list("phone", flat=True)
	return any(phone_key(value) == key for value in (*people, *officiants))


def email_in_use(email, person=None, user=None, officiant=None, owner=None):
	email = (email or "").strip()
	if not email:
		return False
	owner = _owner(owner, person, user, officiant)
	return (
		Person.objects.filter(email__iexact=email).exclude(id__in=owner.persons).exists()
		or User.objects.filter(email__iexact=email).exclude(id__in=owner.users).exists()
	)


def phone_holder(phone, person=None, user=None, officiant=None):
	"""The person (or officiant) other than the owner who already has this number, or None."""
	key = phone_key(phone)
	if not key:
		return None
	owner = Owner(person=person, user=user, officiant=officiant)
	for model, excluded in ((Person, owner.persons), (Officiant, owner.officiants)):
		for record in model.objects.exclude(phone="").exclude(id__in=excluded).only("id", "phone", "first_name", "last_name"):
			if phone_key(record.phone) == key:
				return record
	return None


def email_holder(email, person=None, user=None, officiant=None):
	"""Who already has this email: a person, or for a login its person or officiant when it has one."""
	email = (email or "").strip()
	if not email:
		return None
	owner = Owner(person=person, user=user, officiant=officiant)
	holder = Person.objects.filter(email__iexact=email).exclude(id__in=owner.persons).first()
	if holder is None:
		login = User.objects.filter(email__iexact=email).exclude(id__in=owner.users).first()
		if login is not None:
			holder = (getattr(getattr(login, "member_account", None), "person", None)
					  or getattr(login, "officiant_profile", None) or login)
	return holder


def contact_errors(phone=None, email=None, person=None, user=None, officiant=None):
	"""{"phone": message, "email": message} for whichever of the two is already in use."""
	owner = Owner(person=person, user=user, officiant=officiant)
	errors = {}
	if phone and phone_in_use(phone, owner=owner):
		errors["phone"] = PHONE_IN_USE
	if email and email_in_use(email, owner=owner):
		errors["email"] = EMAIL_IN_USE
	return errors


def contact_error(phone=None, email=None, person=None, user=None, officiant=None, label=""):
	"""One message for a form that reports a single error, e.g. "The bride's phone number is already used ..."."""
	errors = contact_errors(phone=phone, email=email, person=person, user=user, officiant=officiant)
	message = errors.get("phone") or errors.get("email")
	if message and label:
		message = message.replace("This ", f"{label} ", 1)
	return message
