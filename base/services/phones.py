"""
One way to store and show phone numbers across the system.

Stored: the international standard (E.164) with the country code and no spaces, e.g. +250788123456.
Shown: grouped the way the number's own country writes it, e.g. +250 788 123 456 or +256 772 123456.
Typed: anything people normally write. A number without a country code is read as Rwandan
(0788 123 456, 788123456, 250788123456); a foreign number must start with + or 00 and its country code.
"""
import re

import phonenumbers
from phonenumbers import geocoder

DEFAULT_REGION = "RW"
INVALID_PHONE = ("Enter a valid phone number: a Rwandan number like 0788 123 456, "
				 "or a foreign number starting with its country code, like +256 772 123 456.")


def _parse(raw):
	text = (raw or "").strip()
	if not text:
		return None
	if not re.fullmatch(r"[\d\s+\-().]{4,25}", text):
		return False
	if text.startswith("00"):
		text = "+" + text[2:]
	try:
		number = phonenumbers.parse(text, DEFAULT_REGION)
	except phonenumbers.NumberParseException:
		return False
	return number if phonenumbers.is_valid_number(number) else False


def parse_phone(raw):
	"""(stored form, error). A blank number is ("", None)."""
	number = _parse(raw)
	if number is None:
		return "", None
	if number is False:
		return "", INVALID_PHONE
	return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164), None


def normalize_phone(raw):
	"""The stored form of a number, or the text unchanged when it is not a valid number."""
	stored, error = parse_phone(raw)
	return (raw or "").strip() if error else stored


def format_phone(value):
	"""How a number is shown everywhere: +250 788 123 456. Text that is not a valid number is shown as it is."""
	number = _parse(value)
	if not number:
		return (value or "").strip()
	return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.INTERNATIONAL)


def phone_country(value):
	"""The country a number belongs to, e.g. "Rwanda", "Uganda"; blank when unknown."""
	number = _parse(value)
	return geocoder.country_name_for_number(number, "en") if number else ""


def phone_search_digits(query):
	"""Digits to look for in stored numbers when someone searches by phone ("0788 123" finds +250788123...)."""
	digits = re.sub(r"\D", "", query or "")
	if len(digits) < 3:
		return ""
	return digits[1:] if digits.startswith("0") else digits
