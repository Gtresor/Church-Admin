"""SMTP email backend that logs in to Gmail in two steps.

Python's smtplib normally sends "AUTH PLAIN <credentials>" in a single line. On some networks that line
makes the connection drop ("Connection unexpectedly closed") before Gmail answers. Waiting for the
server's prompt first (initial_response_ok=False) works everywhere, so this backend always does that.
"""
import smtplib

from django.core.mail.backends.smtp import EmailBackend as DjangoSMTPBackend


class _TwoStepLoginMixin:
	def login(self, user, password, *, initial_response_ok=True):
		# One method only (AUTH PLAIN, two steps). Falling back to AUTH LOGIN after a refusal makes Gmail hang up,
		# which hides its real answer (for example "Username and Password not accepted").
		self.ehlo_or_helo_if_needed()
		if not self.has_extn("auth"):
			raise smtplib.SMTPNotSupportedError("SMTP AUTH extension not supported by server.")
		self.user, self.password = user, password
		return self.auth("PLAIN", self.auth_plain, initial_response_ok=False)


class _SMTP(_TwoStepLoginMixin, smtplib.SMTP):
	pass


class _SMTP_SSL(_TwoStepLoginMixin, smtplib.SMTP_SSL):
	pass


class EmailBackend(DjangoSMTPBackend):
	@property
	def connection_class(self):
		return _SMTP_SSL if self.use_ssl else _SMTP
