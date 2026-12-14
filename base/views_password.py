"""Forgot password: Django's own reset flow (emailed one-time link), with the church's pages and emails."""
import logging

from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.contrib.auth.forms import PasswordResetForm
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.shortcuts import redirect
from django.template import loader
from django.urls import reverse_lazy

from base.services import security

logger = logging.getLogger(__name__)

RESETS_PER_IP = 5
RESET_WINDOW_SECONDS = 30 * 60


class ReportingPasswordResetForm(PasswordResetForm):
	"""Django's reset form hides sending errors; this one remembers them so the page can say so."""

	send_failed = False

	def send_mail(self, subject_template_name, email_template_name, context, from_email, to_email,
				  html_email_template_name=None):
		subject = "".join(loader.render_to_string(subject_template_name, context).splitlines())
		body = loader.render_to_string(email_template_name, context)
		message = EmailMultiAlternatives(subject, body, from_email, [to_email])
		if html_email_template_name is not None:
			message.attach_alternative(loader.render_to_string(html_email_template_name, context), "text/html")
		try:
			message.send()
		except Exception:
			self.send_failed = True
			logger.exception("Password reset email could not be sent to user %s", context["user"].pk)


class PasswordResetView(auth_views.PasswordResetView):
	form_class = ReportingPasswordResetForm
	template_name = "auth/password_reset_form.html"
	email_template_name = "emails/password_reset.txt"
	html_email_template_name = "emails/password_reset.html"
	subject_template_name = "emails/password_reset_subject.txt"
	success_url = reverse_lazy("password_reset_done")

	def post(self, request, *args, **kwargs):
		key = f"password-resets:{security.client_ip(request)}"
		sent = cache.get(key, 0)
		if sent >= RESETS_PER_IP:
			messages.error(request, "Too many reset requests from this device. Try again in 30 minutes.")
			return redirect("password_reset")
		cache.set(key, sent + 1, RESET_WINDOW_SECONDS)
		return super().post(request, *args, **kwargs)

	def form_valid(self, form):
		response = super().form_valid(form)
		if form.send_failed:
			messages.error(self.request, "We could not send the reset email just now. Please try again in a few "
						   "minutes, or ask the church office to reset your password.")
			return redirect("password_reset")
		return response


class PasswordResetDoneView(auth_views.PasswordResetDoneView):
	template_name = "auth/password_reset_done.html"


class PasswordResetConfirmView(auth_views.PasswordResetConfirmView):
	template_name = "auth/password_reset_confirm.html"
	success_url = reverse_lazy("password_reset_complete")


class PasswordResetCompleteView(auth_views.PasswordResetCompleteView):
	template_name = "auth/password_reset_complete.html"
