from django import template

from base.services.phones import format_phone

register = template.Library()


@register.filter(name="phone")
def phone(value):
	"""+250788123456 -> +250 788 123 456; foreign numbers in their own country's grouping."""
	return format_phone(value)
