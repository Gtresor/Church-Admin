import uuid
import calendar
import csv
import json
import re
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Count, Q
from django.db.models.deletion import ProtectedError
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.generic import TemplateView
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from . import notifications
from django.core.cache import cache
from django.views.decorators.http import require_POST
from .services import security
from .services.phones import format_phone, normalize_phone, parse_phone, phone_country, phone_search_digits
from .services.contacts import contact_error as _contact_taken
from .services.contacts import contact_errors, email_holder, email_in_use, phone_holder, phone_key
from .services import deletion
from ._log import log, notify_member, notify_officiant
from .decorators import member_required, staff_required
from .models import (
	ActivityLog, AdminProfile, AvailableSlot, DeletedRecord, BabyDedication, Baptism, BaptismStatusHistory, BlackoutDate, DedicationStatusHistory,
	Certificate, CounsellingSession, MemberAccount, MemberNotification, Officiant, OfficiantUnavailability, Person, SacramentStatus,
	OFFICIANT_TITLES, ServiceRequestConfig, Wedding,
	WeddingRequest, WeddingStatusHistory, active_marriage_for, age_on, is_married,
)
from .services.certificates import (
	get_design_options,
	generate_baptism_certificate,
	generate_dedication_certificate,
	generate_wedding_certificate,
	render_baptism_preview_pdf,
	render_dedication_preview_pdf,
	render_wedding_preview_pdf,
)
from .services.ai_reports import CHAT_EXAMPLES, answer_system_chat, generate_ai_report
from .services.officiants import assignments_for, awaiting_reply, check_officiant, needs_officiant, ready_to_record
from .decorators import pastor_officiant


DEDICATION_FIXED_DESIGN_TEMPLATE = "dedication_og"
BAPTISM_FIXED_DESIGN_TEMPLATE = "baptism_og"
WEDDING_FIXED_DESIGN_TEMPLATE = "wedding_og"

# A baptism that has taken place is a historical record: it can no longer be cancelled.
BAPTISM_CANCELLABLE_STATUSES = {SacramentStatus.PENDING, SacramentStatus.APPROVED, SacramentStatus.SCHEDULED}
# The office can change its mind: approve a request it declined or cancelled, and decline one it had accepted.
APPROVABLE_STATUSES = {SacramentStatus.PENDING, SacramentStatus.REJECTED, SacramentStatus.CANCELLED}
DECLINABLE_STATUSES = {SacramentStatus.PENDING, SacramentStatus.APPROVED, SacramentStatus.SCHEDULED}
# A member may submit a fresh request once the previous one was cancelled or rejected.
BAPTISM_RESUBMITTABLE_STATUSES = {SacramentStatus.CANCELLED, SacramentStatus.REJECTED}
MEMBER_DELETABLE_REQUEST_STATUSES = {SacramentStatus.PENDING, SacramentStatus.REJECTED}


def home(request):
	if request.user.is_authenticated:
		if request.user.is_superuser:
			return redirect("system_dashboard")
		if request.user.is_staff:
			return redirect("admin_dashboard")
		if pastor_officiant(request.user) is not None:
			return redirect("pastor_dashboard")
		return redirect("member_dashboard")
	return redirect("login")


def _parse_date(value, field_label):
	if not value:
		return None, f"{field_label} is required."
	try:
		return datetime.strptime(value, "%Y-%m-%d").date(), None
	except ValueError:
		return None, f"{field_label} must be a valid date."


def _service_request_config(activity_type):
	config, _ = ServiceRequestConfig.objects.get_or_create(
		activity_type=activity_type,
		defaults={"is_open": True},
	)
	return config


def _delete_member_request(request, kind, obj):
	report = deletion.build_report(kind, obj)
	if report.blockers:
		messages.error(request, report.blockers[0].message)
		return False
	try:
		deletion.perform_deletion(report, request.user, "Deleted at the member's request.")
	except (ProtectedError, ValidationError) as exc:
		messages.error(request, f"The request could not be deleted: {exc}")
		return False
	return True


def _calculate_age(date_of_birth):
	if not date_of_birth:
		return None
	today = timezone.localdate()
	age = today.year - date_of_birth.year
	if (today.month, today.day) < (date_of_birth.month, date_of_birth.day):
		age -= 1
	return max(age, 0)


def _validate_phone(phone_value):
	"""Rwandan numbers may be typed without a country code; a foreign number needs + and its code."""
	return parse_phone(phone_value)[1]


def _phone_q(query):
	"""Search by phone however the number was typed: '0788 123' finds +250788123456."""
	digits = phone_search_digits(query)
	match = Q(phone__icontains=query)
	return match | Q(phone__icontains=digits) if digits else match


def _validate_email_value(email_value):
	if not email_value:
		return None
	try:
		validate_email(email_value)
	except ValidationError:
		return "Email address is invalid."
	return None


def _username_taken(username, exclude_user=None):
	"""Usernames are unique ignoring case: 'Grace' and 'grace' cannot both exist."""
	users = User.objects.filter(username__iexact=username)
	if exclude_user is not None:
		users = users.exclude(pk=exclude_user.pk)
	return users.exists()


def _email_taken(email, exclude_user=None, person=None, officiant=None):
	"""An email belongs to one owner in the whole system (ignoring case). Blank emails are allowed."""
	return email_in_use(email, person=person, user=exclude_user, officiant=officiant)


def _login_identity_error(username, email, exclude_user=None, email_required=False, person=None, officiant=None):
	"""One check for every place a login is created or renamed. Returns an error message or None."""
	if username is not None and _username_taken(username, exclude_user):
		return "That username is already taken."
	if email_required and not email:
		return "An email address is required for this account."
	email_error = _validate_email_value(email)
	if email_error:
		return email_error
	if _email_taken(email, exclude_user, person=person, officiant=officiant):
		return "That email address is already used by someone else in the system."
	return None


def _can_manage_account(actor, target):
	"""Church staff manage member and pastor logins (and their own); only superusers touch other admin accounts."""
	return actor.is_superuser or not (target.is_staff or target.is_superuser) or actor.pk == target.pk


def _is_pastor_login(user):
	return Officiant.objects.filter(user=user).exists() if user is not None and user.pk else False


def _empty_member_form_data():
	return {
		"first_name": "",
		"last_name": "",
		"gender": "",
		"date_of_birth": "",
		"phone": "",
		"email": "",
		"address": "",
		"nationality": "",
		"country": "",
		"province": "",
		"district": "",
		"cell": "",
		"village": "",
		"marital_status": "Single",
		"spouse_name": "",
		"occupation": "",
		"emergency_contact_name": "",
		"emergency_contact_phone": "",
		"username": "",
	}


def _member_form_data_from_post(post_data):
	form_data = _empty_member_form_data()
	if post_data:
		form_data.update({key: value for key, value in post_data.items()})
	return form_data


def _validate_health_document(uploaded_file, role_label):
	return _validate_document(uploaded_file, f"{role_label} health document")


def _validate_document(uploaded_file, label):
	"""A PDF, PNG or JPG of at most 5MB."""
	if not uploaded_file:
		return f"{label} is required."
	allowed_types = {
		"application/pdf",
		"image/png",
		"image/jpeg",
		"image/jpg",
	}
	content_type = getattr(uploaded_file, "content_type", "")
	if content_type not in allowed_types:
		return f"{label} must be PDF, PNG, or JPG."
	if uploaded_file.size > 5 * 1024 * 1024:
		return f"{label} must be 5MB or smaller."
	return None


def _query_without_page(request):
	params = request.GET.copy()
	params.pop("page", None)
	return params.urlencode()


def _selected_int_ids(request, key="selected_ids"):
	values = request.POST.getlist(key)
	result = []
	for value in values:
		try:
			result.append(int(value))
		except (TypeError, ValueError):
			continue
	return result


def _is_married(person):
	"""Return True if the person is currently in an active marriage."""
	return is_married(person)


def login_view(request):
	if request.method == "POST":
		username = request.POST.get("username", "").strip()
		password = request.POST.get("password", "")
		if not username or not password:
			messages.error(request, "Username and password are required.")
			return render(request, "auth/login.html", {"login_error": True, "entered_username": username})

		minutes = security.login_lockout_minutes(username, security.client_ip(request))
		if minutes:
			messages.error(request, f"Too many wrong passwords. Try again in {minutes} minute{'s' if minutes != 1 else ''}, "
						   "or use \"Forgot password?\" to choose a new one.")
			return render(request, "auth/login.html", {"login_error": True, "entered_username": username})

		user = authenticate(request, username=username, password=password)
		if user is None:
			# This wrong password has just locked the account: tell its owner.
			minutes_locked = security.login_lockout_minutes(username, None)
			if minutes_locked:
				locked = User.objects.filter(username__iexact=username, is_active=True).first()
				if locked is not None:
					notifications.send_login_locked(locked, minutes_locked)
				messages.error(request, f"Too many wrong passwords. Try again in {minutes_locked} minutes, "
							   "or use \"Forgot password?\" to choose a new one.")
				return render(request, "auth/login.html", {"login_error": True, "entered_username": username})
			messages.error(request, "Invalid credentials.")
			return render(request, "auth/login.html", {"login_error": True, "entered_username": username})

		login(request, user)
		if user.is_staff:
			AdminProfile.objects.get_or_create(user=user)
			return redirect("system_dashboard" if user.is_superuser else "admin_dashboard")
		if pastor_officiant(user) is not None:
			return redirect("pastor_dashboard")
		return redirect("member_dashboard")
	return render(request, "auth/login.html")


SIGNUP_NO_EMAIL = ("Your member record has no email address, so we cannot send you a sign-up code. "
				   "Please ask the church office to add your email address or to create your account.")
SIGNUP_LOOKUPS_PER_IP = 20


def _signup_lookup_error(message, status, **extra):
	return JsonResponse({"error": message, **extra}, status=status)


@require_POST
def member_account_lookup(request):
	"""Step 1 of sign-up: find the member record and email it a one-time code. No personal details are returned."""
	if request.user.is_authenticated:
		return _signup_lookup_error("You are already signed in.", 400)

	ip_key = f"signup-lookups:{security.client_ip(request)}"
	lookups = cache.get(ip_key, 0)
	if lookups >= SIGNUP_LOOKUPS_PER_IP:
		return _signup_lookup_error("Too many attempts from this device. Try again in 30 minutes.", 429)
	cache.set(ip_key, lookups + 1, security.CODES_WINDOW_SECONDS)

	email = request.POST.get("email", "").strip()
	phone = request.POST.get("phone", "").strip()
	if not email and not phone:
		return _signup_lookup_error("Provide an email address or phone number.", 400)
	field_error = _validate_email_value(email) or _validate_phone(phone)
	if field_error:
		return _signup_lookup_error(field_error, 400)

	matches = Person.objects.filter(is_member=True, is_active=True)
	if email:
		matches = matches.filter(email__iexact=email)
	if phone:
		matches = matches.filter(phone=normalize_phone(phone))
	matches = matches.select_related("member_account")
	match_count = matches.count()
	if match_count == 0:
		return _signup_lookup_error(
			"You do not have access. We could not find an active member record for these details. "
			"Please contact the administrator.", 404)
	if match_count > 1:
		return _signup_lookup_error("Multiple member records matched. Please contact the administrator.", 409)

	person = matches.first()
	if hasattr(person, "member_account"):
		return _signup_lookup_error("A login account already exists for this member. Please log in.", 409,
									login_url=reverse("login"))
	if not person.email:
		return _signup_lookup_error(SIGNUP_NO_EMAIL, 409)
	if security.codes_sent_recently(person.id) >= security.MAX_CODES_PER_PERSON:
		return _signup_lookup_error("We have already sent you several codes. Check your email (and the spam folder), "
									"or try again in 30 minutes.", 429)

	code = security.start_signup(request.session, person)
	if not notifications.send_signup_code(person, code, minutes=int(security.CODE_LIFETIME.total_seconds() // 60)):
		security.cancel_signup(request.session, person.id)
		log(None, "email_failed", ActivityLog.CAT_SYSTEM,
			f"A sign-up code could not be emailed to {person.first_name} {person.last_name}. Check the email settings.",
			audience=ActivityLog.AUDIENCE_SYSTEM)
		return _signup_lookup_error("We could not send the code just now. Please try again in a few minutes, "
									"or ask the church office to create your account.", 503)
	return JsonResponse({"code_sent": True, "sent_to": security.mask_email(person.email)})


def _signup_profile(person):
	return {
		"person_id": str(person.id),
		"first_name": person.first_name,
		"last_name": person.last_name,
		"gender": person.gender,
		"date_of_birth": person.date_of_birth.isoformat() if person.date_of_birth else "",
		"district": person.district,
		"phone": format_phone(person.phone),
		"email": person.email,
	}


def _signup_person(session):
	"""The member record this visitor proved they own with the emailed code, or None."""
	person_id = security.verified_signup_person_id(session)
	if not person_id:
		return None
	return Person.objects.filter(pk=person_id, is_member=True, is_active=True).first()


@require_POST
def member_account_verify(request):
	"""Step 2 of sign-up: check the emailed code. Only then are the member's details shown."""
	if request.user.is_authenticated:
		return _signup_lookup_error("You are already signed in.", 400)
	person_id, error = security.check_signup_code(request.session, request.POST.get("code", ""))
	if error:
		return _signup_lookup_error(error, 400)
	person = _signup_person(request.session)
	if person is None or hasattr(person, "member_account"):
		security.end_signup(request.session)
		return _signup_lookup_error("This member record can no longer be used to sign up. Please contact the church office.", 409)
	return JsonResponse(_signup_profile(person))


def member_register_view(request):
	"""Step 3 of sign-up: choose a username and password for the verified member record."""
	if request.user.is_authenticated:
		if request.user.is_staff:
			return redirect("admin_dashboard")
		return redirect("member_dashboard")

	person = _signup_person(request.session)
	if request.method == "POST":
		username = request.POST.get("username", "").strip()
		password = request.POST.get("password", "")
		confirm_password = request.POST.get("confirm_password", "")
		consented = request.POST.get("privacy_consent") == "on"

		def fail(message):
			messages.error(request, message)
			return render(request, "auth/member_register.html", {
				"form_data": {"username": username},
				"verified_person": _signup_profile(person) if person else None,
			})

		if person is None:
			return fail("Confirm your member record with the code we email you first.")
		if hasattr(person, "member_account"):
			security.end_signup(request.session)
			messages.error(request, "A login account already exists for this member. Please sign in.")
			return redirect("login")
		if len(username) < 3:
			return fail("Username must be at least 3 characters.")
		if _username_taken(username):
			return fail("Username is already taken.")
		if password != confirm_password:
			return fail("Password confirmation does not match.")
		problems = security.password_problems(password, User(username=username, email=person.email,
																first_name=person.first_name, last_name=person.last_name))
		if problems:
			return fail(" ".join(problems))
		if not consented:
			return fail("Read the privacy notice and tick the box to agree before creating your account.")
		if _email_taken(person.email, person=person):
			return fail("That email address is already used by another account. Contact the church office.")

		user = User.objects.create_user(
			username=username,
			password=password,
			email=person.email,
			first_name=person.first_name,
			last_name=person.last_name,
		)
		MemberAccount.objects.create(user=user, person=person, privacy_consent_at=timezone.now())
		security.end_signup(request.session)
		notifications.send_welcome(person, username=user.username)
		log(user, "create", ActivityLog.CAT_MEMBER, f"{person.first_name} {person.last_name} created a member account.")
		login(request, user, backend="django.contrib.auth.backends.ModelBackend")
		messages.success(request, "Account created successfully. Welcome to your member portal.")
		return redirect("member_dashboard")

	return render(request, "auth/member_register.html", {
		"verified_person": _signup_profile(person) if person else None,
	})


@login_required
def logout_view(request):
	logout(request)
	return redirect("login")


@login_required
@staff_required
def admin_profile(request):
	user = request.user
	profile, _ = AdminProfile.objects.get_or_create(user=user)

	if request.method == "POST":
		action = request.POST.get("action", "profile")
		if action == "password":
			current_password = request.POST.get("current_password", "")
			new_password = request.POST.get("new_password", "")
			confirm_password = request.POST.get("confirm_password", "")

			if not current_password or not new_password or not confirm_password:
				messages.error(request, "All password fields are required.")
				return redirect("admin_profile")
			if not user.check_password(current_password):
				messages.error(request, "Current password is incorrect.")
				return redirect("admin_profile")
			problems = security.password_problems(new_password, user)
			if problems:
				messages.error(request, " ".join(problems))
				return redirect("admin_profile")
			if new_password != confirm_password:
				messages.error(request, "New password and confirmation do not match.")
				return redirect("admin_profile")
			if current_password == new_password:
				messages.error(request, "New password must be different from current password.")
				return redirect("admin_profile")

			user.set_password(new_password)
			user.save(update_fields=["password"])
			update_session_auth_hash(request, user)
			messages.success(request, "Password updated successfully.")
			return redirect("admin_profile")

		username = request.POST.get("username", "").strip()
		first_name = request.POST.get("first_name", "").strip()
		last_name = request.POST.get("last_name", "").strip()
		email = request.POST.get("email", "").strip()
		remove_photo = request.POST.get("remove_photo") == "on"
		uploaded_photo = request.FILES.get("profile_photo")

		if not username:
			messages.error(request, "Username is required.")
			return render(request, "admin/profile.html", {"profile": profile})
		identity_error = _login_identity_error(username, email, exclude_user=user, email_required=_is_pastor_login(user))
		if identity_error:
			messages.error(request, identity_error)
			return render(request, "admin/profile.html", {"profile": profile})

		if uploaded_photo:
			if not getattr(uploaded_photo, "content_type", "").startswith("image/"):
				messages.error(request, "Profile picture must be an image file.")
				return render(request, "admin/profile.html", {"profile": profile})
			if uploaded_photo.size > 5 * 1024 * 1024:
				messages.error(request, "Profile picture must be 5MB or smaller.")
				return render(request, "admin/profile.html", {"profile": profile})

		user.username = username
		user.first_name = first_name
		user.last_name = last_name
		user.email = email
		user.save(update_fields=["username", "first_name", "last_name", "email"])

		if remove_photo and profile.profile_photo:
			profile.profile_photo.delete(save=False)
			profile.profile_photo = ""
		if uploaded_photo:
			if profile.profile_photo:
				profile.profile_photo.delete(save=False)
			profile.profile_photo = uploaded_photo
		profile.save()

		messages.success(request, "Admin profile updated.")
		return redirect("admin_profile")

	return render(request, "admin/profile.html", {"profile": profile})


@method_decorator([login_required, staff_required], name="dispatch")
class PersonListView(TemplateView):
    template_name = "admin/person_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        q = self.request.GET.get("q", "").strip()
        person_type = self.request.GET.get("type", "all")

        qs = Person.objects.select_related("member_account").all()
        if q:
            qs = qs.filter(
                Q(first_name__icontains=q) | Q(last_name__icontains=q) |
                _phone_q(q) | Q(email__icontains=q)
            )
        if person_type == "member":
            qs = qs.filter(is_member=True)
        elif person_type == "visitor":
            qs = qs.filter(is_visitor=True)
        elif person_type == "kid":
            qs = qs.filter(is_child_profile=True)
        elif person_type == "other":
            qs = qs.filter(is_member=False, is_visitor=False, is_child_profile=False)
        else:
            person_type = "all"

        paginator = Paginator(qs.order_by("first_name", "last_name"), 25)
        base = Person.objects.all()
        counts = {
            "all": base.count(),
            "member": base.filter(is_member=True).count(),
            "visitor": base.filter(is_visitor=True).count(),
            "kid": base.filter(is_child_profile=True).count(),
            "other": base.filter(is_member=False, is_visitor=False, is_child_profile=False).count(),
        }
        context["page_obj"] = paginator.get_page(self.request.GET.get("page"))
        context["q"] = q
        context["person_type"] = person_type
        context["counts"] = counts
        return context


@login_required
@staff_required
def admin_user_list(request):
	query = request.GET.get("q", "").strip()
	status = request.GET.get("status", "all").strip().lower()
	role = request.GET.get("role", "all").strip().lower()
	member_link = request.GET.get("member_link", "all").strip().lower()
	users = User.objects.select_related("member_account", "admin_profile", "officiant_profile").all().order_by("username")
	if query:
		users = users.filter(
			Q(username__icontains=query)
			| Q(email__icontains=query)
			| Q(first_name__icontains=query)
			| Q(last_name__icontains=query)
		)

	if status == "active":
		users = users.filter(is_active=True)
	elif status == "inactive":
		users = users.filter(is_active=False)

	if role == "superuser":
		users = users.filter(is_superuser=True)
	elif role == "staff":
		users = users.filter(is_staff=True, is_superuser=False)
	elif role == "pastor":
		users = users.filter(officiant_profile__isnull=False)
	elif role == "member":
		users = users.filter(is_staff=False, member_account__isnull=False)

	if member_link == "linked":
		users = users.filter(member_account__isnull=False)
	elif member_link == "unlinked":
		users = users.filter(member_account__isnull=True)

	paginator = Paginator(users, 12)
	return render(
		request,
		"admin/user_list.html",
		{
			"page_obj": paginator.get_page(request.GET.get("page")),
			"q": query,
			"status": status,
			"role": role,
			"member_link": member_link,
			"page_query": _query_without_page(request),
		},
	)


ACCOUNT_TYPES = (
	("member", "Member", "Logs in to the member portal to send requests and see certificates."),
	("pastor", "Pastor", "Logs in to the pastor portal to see their schedule and run counselling."),
	("staff", "Staff", "Church office: manages records, requests, scheduling and reports."),
)


@login_required
@staff_required
def admin_user_create(request):
	"""One place to open a login for a member, a pastor (officiant) or, for superusers, a staff user."""
	can_create_staff = request.user.is_superuser
	members = Person.objects.filter(is_member=True, is_active=True, member_account__isnull=True).order_by("first_name", "last_name")
	officiants = Officiant.objects.filter(is_active=True, user__isnull=True).order_by("name")
	form = request.POST if request.method == "POST" else {"account_type": request.GET.get("type", "member")}
	context = {
		"account_types": [t for t in ACCOUNT_TYPES if t[0] != "staff" or can_create_staff],
		"members": members,
		"officiants": officiants,
		"can_create_staff": can_create_staff,
		"form_data": form,
	}
	if request.method != "POST":
		return render(request, "admin/user_create.html", context)

	def fail(message):
		messages.error(request, message)
		return render(request, "admin/user_create.html", context)

	kind = request.POST.get("account_type", "")
	if kind not in {t[0] for t in context["account_types"]}:
		return fail("Choose what kind of account to create.")
	username = request.POST.get("username", "").strip()
	email = request.POST.get("email", "").strip()
	password = request.POST.get("password", "")
	if not username or not password:
		return fail("Username and a temporary password are required.")
	if password != request.POST.get("confirm_password", ""):
		return fail("The two passwords do not match.")
	person = officiant = None
	if kind == "member":
		person = _pick_by_id(request.POST.get("person_id", ""), members)
		if person is None:
			return fail("Choose the member this account belongs to.")
		first_name, last_name = person.first_name, person.last_name
	elif kind == "pastor":
		officiant = _pick_by_id(request.POST.get("officiant_id", ""), officiants)
		if officiant is None:
			return fail("Choose the officiant this login belongs to.")
		first_name, last_name = officiant.first_name, officiant.last_name
	else:
		first_name = request.POST.get("first_name", "").strip()
		last_name = request.POST.get("last_name", "").strip()
		if not first_name:
			return fail("Enter the staff member's first name.")
	identity_error = _login_identity_error(username, email, email_required=kind == "pastor", person=person,
										   officiant=officiant)
	if identity_error:
		return fail(identity_error)

	user = User(username=username, email=email, first_name=first_name[:150], last_name=last_name[:150])
	if kind == "staff":
		user.is_staff = True
		user.is_superuser = request.POST.get("is_superuser") == "on"
	try:
		validate_password(password, user)
	except ValidationError as exc:
		return fail(" ".join(exc.messages))
	user.set_password(password)

	with transaction.atomic():
		user.save()
		if person is not None:
			MemberAccount.objects.create(user=user, person=person)
			if email and not person.email:
				person.email = email
				person.save(update_fields=["email", "updated_at"])
			who = str(person)
		elif officiant is not None:
			officiant.user = user
			officiant.save(update_fields=["user", "updated_at"])
			who = str(officiant)
		else:
			who = f"{first_name} {last_name}".strip()
	label = "superuser" if user.is_superuser else kind
	log(request.user, "create", ActivityLog.CAT_AUTH, f"{label.title()} account '{username}' created for {who}.",
		audience=ActivityLog.account_audience(user))
	if notifications.send_account_welcome(user, password, label):
		messages.success(request, f"{label.title()} account created. The username and temporary password were emailed "
						 f"to {user.email}, with a reminder to change the password after signing in.")
	else:
		messages.success(request, f"{label.title()} account created. Give {who} the username '{username}' and the "
						 "temporary password, and ask them to change it after logging in.")
	return redirect("admin_user_list")


@login_required
@staff_required
def admin_user_bulk_action(request):
	if request.method != "POST":
		raise Http404

	action = request.POST.get("bulk_action", "").strip().lower()
	selected_ids = _selected_int_ids(request)
	if not selected_ids:
		messages.error(request, "Select at least one user for bulk action.")
		return redirect("admin_user_list")

	users = User.objects.filter(id__in=selected_ids)
	if not users.exists():
		messages.error(request, "No valid users selected.")
		return redirect("admin_user_list")
	if action in ("activate", "deactivate", "delete") and not request.user.is_superuser:
		protected = users.filter(Q(is_staff=True) | Q(is_superuser=True)).exclude(id=request.user.id)
		if protected.exists():
			messages.warning(request, f"{protected.count()} staff or superuser account(s) were skipped: only a "
							 "system administrator can change those.")
			users = users.exclude(id__in=protected.values("id"))

	if action == "activate":
		updated_count = 0
		for user in users:
			if not user.is_active:
				user.is_active = True
				user.save(update_fields=["is_active"])
				member_account = getattr(user, "member_account", None)
				if member_account and member_account.person:
					member_account.person.is_active = True
					member_account.person.save(update_fields=["is_active", "updated_at"])
				updated_count += 1
		messages.success(request, f"{updated_count} user(s) activated.")
		return redirect("admin_user_list")

	if action == "deactivate":
		updated_count = 0
		skipped_self = 0
		staff_touched = False
		for user in users:
			if user.id == request.user.id:
				skipped_self += 1
				continue
			if user.is_active:
				staff_touched = staff_touched or user.is_staff or user.is_superuser
				user.is_active = False
				user.save(update_fields=["is_active"])
				member_account = getattr(user, "member_account", None)
				if member_account and member_account.person:
					member_account.person.is_active = False
					member_account.person.save(update_fields=["is_active", "updated_at"])
				updated_count += 1
		if skipped_self:
			messages.warning(request, "Your own account was skipped for safety.")
		if updated_count:
			log(request.user, "deactivate", ActivityLog.CAT_AUTH, f"{updated_count} account(s) deactivated in bulk.",
				audience=ActivityLog.AUDIENCE_SYSTEM if staff_touched else ActivityLog.AUDIENCE_LOG)
		messages.success(request, f"{updated_count} user(s) deactivated.")
		return redirect("admin_user_list")

	if action == "delete":
		messages.error(request, "Accounts are deleted one at a time, from each account's Delete review page, so every "
					   "deletion has a reason and a saved copy. Use Deactivate to block several accounts at once.")
		return redirect("admin_user_list")

	if action == "export_excel":
		response = HttpResponse(content_type="application/vnd.ms-excel")
		response["Content-Disposition"] = 'attachment; filename="users_export.xls"'
		writer = csv.writer(response, delimiter="\t")
		writer.writerow(["Username", "First Name", "Last Name", "Email", "Role", "Status", "Linked Member"])
		for user in users.order_by("username"):
			role_label = "Superuser" if user.is_superuser else ("Staff" if user.is_staff else "Member")
			status_label = "Active" if user.is_active else "Inactive"
			member_account = getattr(user, "member_account", None)
			linked_member = str(member_account.person) if member_account and member_account.person else "-"
			writer.writerow([user.username, user.first_name, user.last_name, user.email, role_label, status_label, linked_member])
		return response

	if action == "export_pdf":
		response = HttpResponse(content_type="application/pdf")
		response["Content-Disposition"] = 'attachment; filename="users_export.pdf"'
		pdf = canvas.Canvas(response, pagesize=A4)
		width, height = A4
		y = height - 40
		pdf.setFont("Helvetica-Bold", 13)
		pdf.drawString(40, y, "Users Export")
		y -= 18
		pdf.setFont("Helvetica", 9)
		pdf.drawString(40, y, f"Generated On: {timezone.localdate().isoformat()}")
		y -= 18
		pdf.setFont("Helvetica-Bold", 9)
		pdf.drawString(40, y, "Username")
		pdf.drawString(150, y, "Role")
		pdf.drawString(220, y, "Status")
		pdf.drawString(290, y, "Email")
		y -= 12
		pdf.line(40, y, width - 40, y)
		y -= 12
		pdf.setFont("Helvetica", 8)
		for user in users.order_by("username"):
			if y < 50:
				pdf.showPage()
				y = height - 40
				pdf.setFont("Helvetica", 8)
			role_label = "Superuser" if user.is_superuser else ("Staff" if user.is_staff else "Member")
			status_label = "Active" if user.is_active else "Inactive"
			email = user.email or "-"
			if len(email) > 38:
				email = f"{email[:35]}..."
			pdf.drawString(40, y, user.username)
			pdf.drawString(150, y, role_label)
			pdf.drawString(220, y, status_label)
			pdf.drawString(290, y, email)
			y -= 11
		pdf.save()
		return response

	messages.error(request, "Select a valid bulk action.")
	return redirect("admin_user_list")


@login_required
@staff_required
def admin_user_edit(request, user_id):
	target_user = get_object_or_404(User, id=user_id)
	if not _can_manage_account(request.user, target_user):
		messages.error(request, "Only a system administrator (superuser) can manage staff and superuser accounts.")
		return redirect("admin_user_list")
	can_manage_roles = request.user.is_superuser
	linked_member = getattr(target_user, "member_account", None)
	member_person = linked_member.person if linked_member else None

	if request.method == "POST":
		action = request.POST.get("action", "account")

		if action == "account":
			username = request.POST.get("username", "").strip()
			email = request.POST.get("email", "").strip()
			new_password = request.POST.get("new_password", "")
			is_active = request.POST.get("is_active") == "on"
			is_staff = request.POST.get("is_staff") == "on" if can_manage_roles else target_user.is_staff
			is_superuser = request.POST.get("is_superuser") == "on" if can_manage_roles else target_user.is_superuser

			if not username:
				messages.error(request, "Username is required.")
				return redirect("admin_user_edit", user_id=target_user.id)
			identity_error = _login_identity_error(username, email, exclude_user=target_user,
												   email_required=_is_pastor_login(target_user))
			if identity_error:
				messages.error(request, identity_error)
				return redirect("admin_user_edit", user_id=target_user.id)
			problems = security.password_problems(new_password, target_user) if new_password else []
			if problems:
				messages.error(request, " ".join(problems))
				return redirect("admin_user_edit", user_id=target_user.id)

			if target_user.id == request.user.id:
				if not is_active:
					messages.error(request, "You cannot deactivate your own account.")
					return redirect("admin_user_edit", user_id=target_user.id)
				if request.user.is_superuser and not is_superuser:
					messages.error(request, "You cannot remove your own superuser rights.")
					return redirect("admin_user_edit", user_id=target_user.id)

			def _role(staff, superuser):
				return "superuser" if superuser else ("staff" if staff else "no admin rights")

			old_role = _role(target_user.is_staff, target_user.is_superuser)
			was_active = target_user.is_active
			target_user.username = username
			target_user.email = email
			target_user.is_active = is_active
			target_user.is_staff = is_staff
			target_user.is_superuser = is_superuser
			target_user.save(update_fields=["username", "email", "is_active", "is_staff", "is_superuser"])
			new_role = _role(is_staff, is_superuser)
			if new_role != old_role:
				log(request.user, "update", ActivityLog.CAT_AUTH, f"Account '{username}' role changed: {old_role} → {new_role}.",
					audience=ActivityLog.AUDIENCE_SYSTEM)
			if was_active != is_active:
				log(request.user, "activate" if is_active else "deactivate", ActivityLog.CAT_AUTH,
					f"Account '{username}' {'activated' if is_active else 'deactivated'}.",
					audience=ActivityLog.account_audience(target_user))
			if new_password and target_user.id != request.user.id:
				log(request.user, "update", ActivityLog.CAT_AUTH, f"Password reset for account '{username}'.",
					audience=ActivityLog.account_audience(target_user))

			if new_password:
				target_user.set_password(new_password)
				target_user.save(update_fields=["password"])
				if target_user.id == request.user.id:
					update_session_auth_hash(request, target_user)
				messages.success(request, "Account details and password updated.")
			else:
				messages.success(request, "Account details updated.")
			return redirect("admin_user_edit", user_id=target_user.id)

		if action == "personal":
			first_name = request.POST.get("first_name", "").strip()
			last_name = request.POST.get("last_name", "").strip()
			if not first_name or not last_name:
				messages.error(request, "First and last name are required.")
				return redirect("admin_user_edit", user_id=target_user.id)

			if member_person:
				gender = request.POST.get("gender", "").strip()
				dob_raw = request.POST.get("date_of_birth", "").strip()
				dob_value, dob_error = _parse_date(dob_raw, "Date of birth")
				if not gender or dob_error:
					messages.error(request, dob_error or "Gender and date of birth are required.")
					return redirect("admin_user_edit", user_id=target_user.id)
				if dob_value and dob_value > timezone.localdate():
					messages.error(request, "Date of birth cannot be in the future.")
					return redirect("admin_user_edit", user_id=target_user.id)

				member_person.first_name = first_name
				member_person.last_name = last_name
				member_person.gender = gender
				member_person.date_of_birth = dob_value
				member_person.save(update_fields=["first_name", "last_name", "gender", "date_of_birth", "updated_at"])
			else:
				target_user.first_name = first_name
				target_user.last_name = last_name
				target_user.save(update_fields=["first_name", "last_name"])

			if target_user.first_name != first_name or target_user.last_name != last_name:
				target_user.first_name = first_name
				target_user.last_name = last_name
				target_user.save(update_fields=["first_name", "last_name"])

			messages.success(request, "Personal profile updated.")
			return redirect("admin_user_edit", user_id=target_user.id)

		if action == "contact":
			email = request.POST.get("email", "").strip()
			phone = request.POST.get("phone", "").strip()
			address = request.POST.get("address", "").strip()
			email_error = _login_identity_error(None, email, exclude_user=target_user,
												email_required=_is_pastor_login(target_user))
			phone_error = _validate_phone(phone) or _contact_taken(phone=phone, user=target_user)
			if email_error or phone_error:
				messages.error(request, email_error or phone_error)
				return redirect("admin_user_edit", user_id=target_user.id)

			target_user.email = email
			target_user.save(update_fields=["email"])

			if member_person:
				member_person.email = email
				member_person.phone = phone
				member_person.address = address
				member_person.save(update_fields=["email", "phone", "address", "updated_at"])

			messages.success(request, "Contact information updated.")
			return redirect("admin_user_edit", user_id=target_user.id)

		messages.error(request, "Invalid action.")
		return redirect("admin_user_edit", user_id=target_user.id)

	baptism_record = Baptism.objects.filter(person=member_person).first() if member_person else None
	dedication_requests_count = (
		BabyDedication.objects.filter(Q(father=member_person) | Q(mother=member_person)).count() if member_person else 0
	)
	wedding_count = Wedding.objects.filter(Q(groom=member_person) | Q(bride=member_person)).count() if member_person else 0
	certificate_count = _member_certificates(member_person).count() if member_person else 0
	return render(
		request,
		"admin/user_edit.html",
		{
			"target_user": target_user,
			"linked_member": linked_member,
			"member_person": member_person,
			"baptism_record": baptism_record,
			"dedication_requests_count": dedication_requests_count,
			"wedding_count": wedding_count,
			"certificate_count": certificate_count,
			"gender_choices": Person.GENDER_CHOICES,
			"can_manage_roles": can_manage_roles,
		},
	)


@login_required
@staff_required
def admin_user_toggle_active(request, user_id):
	if request.method != "POST":
		raise Http404

	target_user = get_object_or_404(User, id=user_id)
	if target_user.id == request.user.id:
		messages.error(request, "You cannot deactivate your own account.")
		return redirect("admin_user_list")
	if not _can_manage_account(request.user, target_user):
		messages.error(request, "Only a system administrator (superuser) can change staff and superuser accounts.")
		return redirect("admin_user_list")

	target_user.is_active = not target_user.is_active
	target_user.save(update_fields=["is_active"])
	log(request.user, "activate" if target_user.is_active else "deactivate", ActivityLog.CAT_AUTH,
		f"Account '{target_user.username}' {'activated' if target_user.is_active else 'deactivated'}.",
		audience=ActivityLog.account_audience(target_user))

	member_account = getattr(target_user, "member_account", None)
	if member_account and member_account.person:
		member_account.person.is_active = target_user.is_active
		member_account.person.save(update_fields=["is_active", "updated_at"])

	if target_user.is_active:
		messages.success(request, f"User '{target_user.username}' has been activated.")
	else:
		messages.warning(request, f"User '{target_user.username}' has been deactivated.")

	return redirect("admin_user_list")


@method_decorator([login_required, staff_required], name="dispatch")
class AdminDashboardView(TemplateView):
	template_name = "admin/dashboard.html"

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		today = timezone.localdate()
		month_start = today.replace(day=1)

		context["needs_officiant"] = needs_officiant()
		context["awaiting_reply"] = awaiting_reply()
		context["ready_to_record"] = ready_to_record()

		# ── Stat cards ────────────────────────────────────────────────────────
		context["total_members"] = Person.objects.filter(is_member=True).count()
		context["pending_baptisms"] = Baptism.objects.filter(status=SacramentStatus.PENDING).count()
		context["pending_dedications"] = BabyDedication.objects.filter(status=SacramentStatus.PENDING).count()
		context["pending_weddings"] = Wedding.objects.filter(
			status__in=[SacramentStatus.PENDING, SacramentStatus.APPROVED]
		).count() + WeddingRequest.objects.filter(status=SacramentStatus.PENDING).count()
		context["total_weddings"] = Wedding.objects.count()
		# People actually baptised / children dedicated (recorded in the register), plus every request ever made.
		context["total_baptisms"] = Baptism.objects.filter(status=SacramentStatus.COMPLETED).count()
		context["all_baptism_requests"] = Baptism.objects.count()
		context["total_dedications"] = BabyDedication.objects.filter(status=SacramentStatus.COMPLETED).count()
		context["all_dedication_requests"] = BabyDedication.objects.count()
		context["certificates_issued"] = Certificate.objects.count()
		context["new_members_this_month"] = Person.objects.filter(
			is_member=True, date_joined__gte=month_start
		).count()
		context["active_officiants"] = Officiant.objects.filter(is_active=True).count()
		context["new_visitors_this_month"] = Person.objects.filter(
			is_visitor=True, first_visit_date__gte=month_start
		).count()
		context["total_visitors"] = Person.objects.filter(is_visitor=True).count()

		# ── Upcoming services (with days_away) ────────────────────────────────
		upcoming_services = []
		for item in Baptism.objects.select_related("person").filter(baptism_date__gte=today).order_by("baptism_date")[:10]:
			upcoming_services.append({
				"service": "Baptism",
				"name": str(item.person),
				"date": item.baptism_date,
				"days_away": (item.baptism_date - today).days,
				"url": reverse("admin_baptism_review", kwargs={"baptism_id": item.id}),
			})
		for item in BabyDedication.objects.select_related("child").filter(dedication_date__gte=today).order_by("dedication_date")[:10]:
			upcoming_services.append({
				"service": "Dedication",
				"name": str(item.child),
				"date": item.dedication_date,
				"days_away": (item.dedication_date - today).days,
				"url": reverse("admin_dedication_review", kwargs={"dedication_id": item.id}),
			})
		for item in Wedding.objects.select_related("groom", "bride").filter(wedding_date__gte=today).exclude(marriage_resolution=Wedding.RESOLUTION_ANNULLED).order_by("wedding_date")[:10]:
			upcoming_services.append({
				"service": "Wedding",
				"name": f"{item.groom} & {item.bride}",
				"date": item.wedding_date,
				"days_away": (item.wedding_date - today).days,
				"url": reverse("admin_wedding_review", kwargs={"wedding_id": item.id}),
			})
		context["upcoming_services"] = sorted(upcoming_services, key=lambda v: v["date"])[:8]

		# ── Pending actions (unified, sorted oldest-first) ────────────────────
		pending_actions = []
		for b in Baptism.objects.filter(status=SacramentStatus.PENDING).select_related("person").order_by("created_at")[:5]:
			pending_actions.append({
				"service": "Baptism",
				"name": str(b.person),
				"status": b.status,
				"age": (today - b.created_at.date()).days,
				"url": reverse("admin_baptism_review", kwargs={"baptism_id": b.id}),
			})
		for d in BabyDedication.objects.filter(status=SacramentStatus.PENDING).select_related("child").order_by("created_at")[:5]:
			pending_actions.append({
				"service": "Dedication",
				"name": str(d.child),
				"status": d.status,
				"age": (today - d.created_at.date()).days,
				"url": reverse("admin_dedication_review", kwargs={"dedication_id": d.id}),
			})
		for wrequest in WeddingRequest.objects.filter(
			status=SacramentStatus.PENDING
		).select_related("submitter", "partner").order_by("created_at")[:5]:
			partner_name = str(wrequest.partner) if wrequest.partner else "Partner details pending"
			pending_actions.append({
				"service": "Wedding",
				"name": f"{wrequest.submitter} & {partner_name}",
				"status": wrequest.status,
				"age": (today - wrequest.created_at.date()).days,
				"url": reverse("admin_wedding_request_review", kwargs={"request_id": wrequest.id}),
			})
		for w in Wedding.objects.filter(
			status__in=[SacramentStatus.PENDING, SacramentStatus.APPROVED]
		).select_related("groom", "bride").order_by("created_at")[:5]:
			pending_actions.append({
				"service": "Wedding",
				"name": f"{w.groom} & {w.bride}",
				"status": w.status,
				"age": (today - w.created_at.date()).days,
				"url": reverse("admin_wedding_review", kwargs={"wedding_id": w.id}),
			})
		context["pending_actions"] = sorted(pending_actions, key=lambda x: x["age"], reverse=True)[:10]

		# ── 6-month activity chart data ───────────────────────────────────────
		chart_labels, chart_baptisms, chart_dedications, chart_weddings = [], [], [], []
		for offset in range(5, -1, -1):
			mo = today.month - offset
			yr = today.year
			if mo <= 0:
				mo += 12
				yr -= 1
			chart_labels.append(calendar.month_abbr[mo])
			chart_baptisms.append(Baptism.objects.filter(created_at__year=yr, created_at__month=mo).count())
			chart_dedications.append(BabyDedication.objects.filter(created_at__year=yr, created_at__month=mo).count())
			chart_weddings.append(Wedding.objects.filter(created_at__year=yr, created_at__month=mo).count())
		context["chart_labels"] = json.dumps(chart_labels)
		context["chart_baptisms"] = json.dumps(chart_baptisms)
		context["chart_dedications"] = json.dumps(chart_dedications)
		context["chart_weddings"] = json.dumps(chart_weddings)

		_seven_days_ago = timezone.now() - timedelta(days=7)
		context["recent_certificates"] = (
			Certificate.objects
			.filter(created_at__gte=_seven_days_ago)
			.order_by("-issued_date", "-created_at")[:5]
		)
		return context


@method_decorator([login_required, member_required], name="dispatch")
class MemberDashboardView(TemplateView):
	template_name = "member/dashboard.html"

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		member = self.request.user.member_account
		context["baptism"] = Baptism.objects.filter(person=member.person).first()
		context["dedications"] = BabyDedication.objects.filter(
			Q(father=member.person) | Q(mother=member.person)
		).order_by("-created_at")
		context["wedding_requests"] = WeddingRequest.objects.filter(
			submitter=member.person
		).order_by("-created_at")
		my_weddings = list(
			Wedding.objects.filter(
				Q(groom=member.person) | Q(bride=member.person)
			).order_by("-created_at")
		)
		wedding_cert_map = {
			str(c.object_id): c
			for c in Certificate.objects.filter(
				service_type=Certificate.WEDDING,
				object_id__in=[w.id for w in my_weddings],
			).exclude(certificate_file="")
		}
		context["my_weddings"] = [
			{"wedding": w, "cert": wedding_cert_map.get(str(w.id)), "partner": w.bride if w.groom_id == member.person.id else w.groom}
			for w in my_weddings
		]
		context["certificates"] = _member_certificates(member.person)
		context["recent_certificates"] = _member_certificates(member.person)[:5]
		context["pending_requests"] = Baptism.objects.filter(
			person=member.person, status__in=[SacramentStatus.PENDING, SacramentStatus.APPROVED, SacramentStatus.SCHEDULED]
		).count() + BabyDedication.objects.filter(
			Q(father=member.person) | Q(mother=member.person),
			status__in=[SacramentStatus.PENDING, SacramentStatus.APPROVED, SacramentStatus.SCHEDULED],
		).count() + WeddingRequest.objects.filter(
			submitter=member.person,
			status__in=[SacramentStatus.PENDING, SacramentStatus.APPROVED],
		).count()
		return context


@method_decorator([login_required, staff_required], name="dispatch")
class MemberListView(TemplateView):
	template_name = "admin/member_list.html"

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		query = self.request.GET.get("q", "").strip()
		status = self.request.GET.get("status", "all").strip().lower()
		members = Person.objects.select_related("member_account").filter(is_member=True)
		if query:
			members = members.filter(
				Q(first_name__icontains=query)
				| Q(last_name__icontains=query)
				| Q(email__icontains=query)
				| _phone_q(query)
			)
		if status == "active":
			members = members.filter(is_active=True)
		elif status == "inactive":
			members = members.filter(is_active=False)
		paginator = Paginator(members, 10)
		context["page_obj"] = paginator.get_page(self.request.GET.get("page"))
		context["q"] = query
		context["status"] = status
		context["page_query"] = _query_without_page(self.request)
		return context


@method_decorator([login_required, staff_required], name="dispatch")
class VisitorListView(TemplateView):
    template_name = "admin/visitor_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        q = self.request.GET.get("q", "").strip()
        visitors = Person.objects.filter(is_visitor=True).order_by("-first_visit_date", "-created_at")
        if q:
            visitors = visitors.filter(
                Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
                | _phone_q(q)
                | Q(email__icontains=q)
            )
        paginator = Paginator(visitors, 25)
        page_number = self.request.GET.get("page")
        page_obj = paginator.get_page(page_number)
        context.update({"page_obj": page_obj, "q": q, "page_query": f"q={q}&"})
        return context


@login_required
@staff_required
def visitor_register(request):
    if request.method == "POST":
        first_name = request.POST.get("first_name", "").strip()
        last_name = request.POST.get("last_name", "").strip()
        phone = request.POST.get("phone", "").strip()
        gender = request.POST.get("gender", "")
        dob_raw = request.POST.get("date_of_birth", "").strip()
        email = request.POST.get("email", "").strip()
        address = request.POST.get("address", "").strip()
        visitor_notes = request.POST.get("visitor_notes", "").strip()

        errors = []
        if not first_name:
            errors.append("First name is required.")
        if not last_name:
            errors.append("Last name is required.")
        if not phone:
            errors.append("Phone number is required.")
        errors.extend(contact_errors(phone=phone, email=email).values())

        dob = None
        if dob_raw:
            try:
                dob = date.fromisoformat(dob_raw)
            except ValueError:
                errors.append("Invalid date of birth format.")

        if not errors:
            Person.objects.create(
                first_name=first_name,
                last_name=last_name,
                gender=gender or "Other",
                date_of_birth=dob,
                phone=phone,
                email=email,
                address=address,
                is_visitor=True,
                first_visit_date=date.today(),
                visit_count=1,
                visitor_notes=visitor_notes,
                is_active=True,
            )
            return redirect(reverse("admin_visitor_list") + "?registered=1")

        return render(request, "admin/visitor_register.html", {
            "errors": errors,
            "post": request.POST,
        })

    return render(request, "admin/visitor_register.html", {})


@login_required
@staff_required
def visitor_checkin(request, person_id):
    if request.method != "POST":
        return redirect("admin_visitor_list")
    visitor = get_object_or_404(Person, id=person_id, is_visitor=True)
    visitor.visit_count += 1
    visitor.save(update_fields=["visit_count", "updated_at"])
    return redirect(request.POST.get("next", reverse("admin_visitor_list")))


@login_required
@staff_required
def visitor_convert_to_member(request, person_id):
    if request.method != "POST":
        return redirect("admin_visitor_list")
    person = get_object_or_404(Person, id=person_id, is_visitor=True)
    base_username = f"{person.first_name.lower()}.{person.last_name.lower()}".replace(" ", "")
    username = base_username
    counter = 1
    while _username_taken(username):
        username = f"{base_username}{counter}"
        counter += 1
    temp_password = User.objects.make_random_password(length=12)
    login_email = "" if _email_taken(person.email, person=person) else (person.email or "")
    if person.email and not login_email:
        messages.warning(request, f"{person.email} is already used by someone else in the system, so this login was created without an email.")
    user = User.objects.create_user(
        username=username,
        password=temp_password,
        email=login_email,
        first_name=person.first_name,
        last_name=person.last_name,
    )
    person.is_visitor = False
    person.is_member = True
    person.date_joined = date.today()
    person.save(update_fields=["is_visitor", "is_member", "date_joined", "updated_at"])
    MemberAccount.objects.create(user=user, person=person)
    notifications.send_welcome(person, username=user.username, temp_password=temp_password)
    log(request.user, "update", ActivityLog.CAT_MEMBER, f"{person.first_name} {person.last_name} converted from visitor to member.")
    return redirect(reverse("admin_member_edit", args=[person.id]))


@method_decorator([login_required, staff_required], name="dispatch")
class KidsListView(TemplateView):
	template_name = "admin/kid_list.html"

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		query = self.request.GET.get("q", "").strip()
		status = self.request.GET.get("status", "all").strip().lower()
		kids = Person.objects.filter(is_child_profile=True).order_by("last_name", "first_name")
		if query:
			kids = kids.filter(
				Q(first_name__icontains=query)
				| Q(last_name__icontains=query)
				| Q(email__icontains=query)
				| _phone_q(query)
			)
		if status == "active":
			kids = kids.filter(is_active=True)
		elif status == "inactive":
			kids = kids.filter(is_active=False)
		paginator = Paginator(kids, 10)
		context["page_obj"] = paginator.get_page(self.request.GET.get("page"))
		context["q"] = query
		context["status"] = status
		context["page_query"] = _query_without_page(self.request)
		context["today"] = timezone.localdate()
		return context


@login_required
@staff_required
def kid_create(request):
	if request.method == "POST":
		first_name = request.POST.get("first_name", "").strip()
		last_name = request.POST.get("last_name", "").strip()
		gender = request.POST.get("gender", "").strip()
		date_of_birth, dob_error = _parse_date(request.POST.get("date_of_birth", ""), "Date of birth")
		phone = request.POST.get("phone", "").strip()
		email = request.POST.get("email", "").strip()
		address = request.POST.get("address", "").strip()
		email_error = _validate_email_value(email) or _contact_taken(email=email)
		phone_error = _validate_phone(phone) or _contact_taken(phone=phone)

		if not first_name or not last_name or not gender or dob_error:
			messages.error(request, dob_error or "First name, last name, gender, and date of birth are required.")
			return render(request, "admin/kid_form.html")
		if date_of_birth and date_of_birth > timezone.localdate():
			messages.error(request, "Date of birth cannot be in the future.")
			return render(request, "admin/kid_form.html")
		if email_error or phone_error:
			messages.error(request, email_error or phone_error)
			return render(request, "admin/kid_form.html")

		Person.objects.create(
			first_name=first_name,
			last_name=last_name,
			gender=gender,
			date_of_birth=date_of_birth,
			phone=phone,
			email=email,
			address=address,
			is_member=False,
			is_child_profile=True,
			is_active=True,
		)
		messages.success(request, "Kid profile created successfully.")
		return redirect("admin_kid_list")
	return render(request, "admin/kid_form.html")


@login_required
@staff_required
def kid_edit(request, person_id):
	person = get_object_or_404(Person, id=person_id, is_child_profile=True)
	if request.method == "POST":
		first_name = request.POST.get("first_name", "").strip()
		last_name = request.POST.get("last_name", "").strip()
		gender = request.POST.get("gender", "").strip()
		date_of_birth, dob_error = _parse_date(request.POST.get("date_of_birth", ""), "Date of birth")
		email = request.POST.get("email", "").strip()
		phone = request.POST.get("phone", "").strip()
		email_error = _validate_email_value(email) or _contact_taken(email=email, person=person)
		phone_error = _validate_phone(phone) or _contact_taken(phone=phone, person=person)

		if not first_name or not last_name or not gender or dob_error:
			messages.error(request, dob_error or "Required fields are missing.")
			return render(request, "admin/kid_form.html", {"person": person})
		if date_of_birth and date_of_birth > timezone.localdate():
			messages.error(request, "Date of birth cannot be in the future.")
			return render(request, "admin/kid_form.html", {"person": person})
		if email_error or phone_error:
			messages.error(request, email_error or phone_error)
			return render(request, "admin/kid_form.html", {"person": person})

		person.first_name = first_name
		person.last_name = last_name
		person.gender = gender
		person.date_of_birth = date_of_birth
		person.phone = phone
		person.email = email
		person.address = request.POST.get("address", "").strip()
		person.is_active = request.POST.get("is_active") == "on"
		person.is_child_profile = True
		person.save()
		messages.success(request, "Kid profile updated.")
		return redirect("admin_kid_list")
	return render(request, "admin/kid_form.html", {"person": person})


@login_required
@staff_required
def kid_delete(request, person_id):
	"""Deleting always goes through the delete review page."""
	return redirect("admin_delete_review", kind="kid", pk=person_id)


@login_required
@staff_required
def member_create(request):
	base_context = {
		"person": _empty_member_form_data(),
		"form_data": _empty_member_form_data(),
		"marital_status_choices": Person.MARITAL_STATUS_CHOICES,
		"is_edit": False,
	}
	if request.method == "POST":
		form_data = _member_form_data_from_post(request.POST)
		first_name = request.POST.get("first_name", "").strip()
		last_name = request.POST.get("last_name", "").strip()
		gender = request.POST.get("gender", "").strip()
		date_of_birth, dob_error = _parse_date(request.POST.get("date_of_birth", ""), "Date of birth")
		phone = request.POST.get("phone", "").strip()
		email = request.POST.get("email", "").strip()
		address = request.POST.get("address", "").strip()
		nationality = request.POST.get("nationality", "").strip()
		country = request.POST.get("country", "").strip()
		province = request.POST.get("province", "").strip()
		district = request.POST.get("district", "").strip()
		cell = request.POST.get("cell", "").strip()
		village = request.POST.get("village", "").strip()
		marital_status = request.POST.get("marital_status", "Single").strip() or "Single"
		spouse_name = request.POST.get("spouse_name", "").strip()
		occupation = request.POST.get("occupation", "").strip()
		emergency_contact_name = request.POST.get("emergency_contact_name", "").strip()
		emergency_contact_phone = request.POST.get("emergency_contact_phone", "").strip()
		username = request.POST.get("username", "").strip()
		password = request.POST.get("password", "")
		create_account = request.POST.get("create_account") == "on"
		email_error = _validate_email_value(email) or _contact_taken(email=email)
		phone_error = _validate_phone(phone) or _contact_taken(phone=phone)
		emergency_phone_error = _validate_phone(emergency_contact_phone)

		if date_of_birth and date_of_birth > timezone.localdate():
			messages.error(request, "Date of birth cannot be in the future.")
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if not first_name or not last_name or not gender or dob_error:
			messages.error(request, dob_error or "Fill all required member fields.")
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if create_account and (not username or security.password_problems(password, User(username=username, email=email))):
			messages.error(request, "Fill a username and choose a stronger password: "
						   + " ".join(security.password_problems(password, User(username=username, email=email))))
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if email_error or phone_error:
			messages.error(request, email_error or phone_error)
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if emergency_phone_error:
			messages.error(request, emergency_phone_error.replace("Phone", "Emergency contact phone"))
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if marital_status not in {"Single", "Married", "Widowed", "Divorced"}:
			messages.error(request, "Select a valid marital status.")
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if marital_status == "Married" and not spouse_name:
			messages.error(request, "Spouse name is required when marital status is married.")
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		identity_error = _login_identity_error(username, email) if create_account else None
		if identity_error:
			messages.error(request, identity_error)
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})

		person = Person.objects.create(
			first_name=first_name,
			last_name=last_name,
			gender=gender,
			date_of_birth=date_of_birth,
			phone=phone,
			email=email,
			address=address,
			nationality=nationality,
			country=country,
			province=province,
			district=district,
			cell=cell,
			village=village,
			marital_status=marital_status,
			spouse_name=spouse_name if marital_status == "Married" else "",
			occupation=occupation,
			emergency_contact_name=emergency_contact_name,
			emergency_contact_phone=emergency_contact_phone,
			is_member=True,
			date_joined=timezone.localdate(),
			is_active=True,
		)
		if create_account:
			user = User.objects.create_user(username=username, password=password, email=email)
			MemberAccount.objects.create(user=user, person=person)
			notifications.send_welcome(person, username=username, temp_password=password)
			log(request.user, "create", ActivityLog.CAT_MEMBER, f"Admin created member account for {person.first_name} {person.last_name}.")
			messages.success(request, "Member and user account created successfully.")
		else:
			log(request.user, "create", ActivityLog.CAT_MEMBER, f"Admin created member profile for {person.first_name} {person.last_name}.")
			messages.success(request, "Member created successfully.")
		return redirect("admin_member_list")
	return render(request, "admin/member_form.html", base_context)


@login_required
@staff_required
def member_edit(request, person_id):
	person = get_object_or_404(Person, id=person_id, is_member=True)
	try:
		has_member_account = hasattr(person, "member_account")
	except MemberAccount.DoesNotExist:
		has_member_account = False
	base_context = {
		"person": person,
		"form_data": _empty_member_form_data(),
		"marital_status_choices": Person.MARITAL_STATUS_CHOICES,
		"is_edit": True,
		"has_member_account": has_member_account,
	}
	if request.method == "POST":
		form_data = _member_form_data_from_post(request.POST)
		first_name = request.POST.get("first_name", "").strip()
		last_name = request.POST.get("last_name", "").strip()
		gender = request.POST.get("gender", "").strip()
		date_of_birth, dob_error = _parse_date(request.POST.get("date_of_birth", ""), "Date of birth")
		email = request.POST.get("email", "").strip()
		phone = request.POST.get("phone", "").strip()
		nationality = request.POST.get("nationality", "").strip()
		country = request.POST.get("country", "").strip()
		province = request.POST.get("province", "").strip()
		district = request.POST.get("district", "").strip()
		cell = request.POST.get("cell", "").strip()
		village = request.POST.get("village", "").strip()
		marital_status = request.POST.get("marital_status", "Single").strip() or "Single"
		spouse_name = request.POST.get("spouse_name", "").strip()
		occupation = request.POST.get("occupation", "").strip()
		emergency_contact_name = request.POST.get("emergency_contact_name", "").strip()
		emergency_contact_phone = request.POST.get("emergency_contact_phone", "").strip()
		create_account = request.POST.get("create_account") == "on"
		username = request.POST.get("username", "").strip()
		password = request.POST.get("password", "")
		email_error = _validate_email_value(email) or _contact_taken(email=email, person=person)
		phone_error = _validate_phone(phone) or _contact_taken(phone=phone, person=person)
		emergency_phone_error = _validate_phone(emergency_contact_phone)
		if not first_name or not last_name or not gender or dob_error:
			messages.error(request, dob_error or "Required fields are missing.")
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if date_of_birth and date_of_birth > timezone.localdate():
			messages.error(request, "Date of birth cannot be in the future.")
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if email_error or phone_error:
			messages.error(request, email_error or phone_error)
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if emergency_phone_error:
			messages.error(request, emergency_phone_error.replace("Phone", "Emergency contact phone"))
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if marital_status not in {"Single", "Married", "Widowed", "Divorced"}:
			messages.error(request, "Select a valid marital status.")
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if marital_status == "Married" and not spouse_name:
			messages.error(request, "Spouse name is required when marital status is married.")
			return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		if create_account and not has_member_account:
			if not username or security.password_problems(password, User(username=username, email=email)):
				messages.error(request, "Fill a username and choose a stronger password: "
							   + " ".join(security.password_problems(password, User(username=username, email=email))))
				return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
			identity_error = _login_identity_error(username, email, person=person)
			if identity_error:
				messages.error(request, identity_error)
				return render(request, "admin/member_form.html", {**base_context, "form_data": form_data})
		person.first_name = first_name
		person.last_name = last_name
		person.gender = gender
		person.date_of_birth = date_of_birth
		person.phone = phone
		person.email = email
		person.address = request.POST.get("address", "").strip()
		person.nationality = nationality
		person.country = country
		person.province = province
		person.district = district
		person.cell = cell
		person.village = village
		person.marital_status = marital_status
		person.spouse_name = spouse_name if marital_status == "Married" else ""
		person.occupation = occupation
		person.emergency_contact_name = emergency_contact_name
		person.emergency_contact_phone = emergency_contact_phone
		person.is_active = request.POST.get("is_active") == "on"
		person.save()
		if create_account and not has_member_account:
			user = User.objects.create_user(
				username=username,
				password=password,
				email=email,
				first_name=person.first_name,
				last_name=person.last_name,
			)
			MemberAccount.objects.create(user=user, person=person)
			notifications.send_welcome(person, username=username, temp_password=password)
			log(request.user, "update", ActivityLog.CAT_MEMBER, f"Admin created a user account for {person.first_name} {person.last_name}.")
		messages.success(request, "Member updated.")
		return redirect("admin_member_list")
	return render(request, "admin/member_form.html", base_context)


@login_required
@staff_required
def admin_person_detail(request, person_id):
    person = get_object_or_404(
        Person.objects.prefetch_related(
            "father_dedications__child",
            "mother_dedications__child",
            "groom_weddings__bride",
            "bride_weddings__groom",
            "child_dedications",
        ).select_related("member_account"),
        id=person_id,
    )
    try:
        baptism = person.baptism
    except Exception:
        baptism = Baptism.objects.filter(person=person).first()
    profile_photo = None
    if hasattr(person, "member_account") and person.member_account and person.member_account.profile_photo:
        profile_photo = person.member_account.profile_photo
    return render(request, "admin/person_detail.html", {
        "person": person,
        "baptism": baptism,
        "profile_photo": profile_photo,
    })


@login_required
@staff_required
def admin_person_edit(request, person_id):
	person = get_object_or_404(Person, id=person_id)

	if request.method == "POST":
		first_name = request.POST.get("first_name", "").strip()
		last_name = request.POST.get("last_name", "").strip()
		gender = request.POST.get("gender", "").strip()
		date_of_birth, dob_error = _parse_date(request.POST.get("date_of_birth", ""), "Date of birth")
		email = request.POST.get("email", "").strip()
		phone = request.POST.get("phone", "").strip()
		address = request.POST.get("address", "").strip()
		email_error = _validate_email_value(email) or _contact_taken(email=email, person=person)
		phone_error = _validate_phone(phone) or _contact_taken(phone=phone, person=person)

		if not first_name or not last_name or not gender or dob_error:
			messages.error(request, dob_error or "First name, last name, gender and date of birth are required.")
			return render(request, "admin/person_edit.html", {"person": person})

		if date_of_birth and date_of_birth > timezone.localdate():
			messages.error(request, "Date of birth cannot be in the future.")
			return render(request, "admin/person_edit.html", {"person": person})

		if email_error or phone_error:
			messages.error(request, email_error or phone_error)
			return render(request, "admin/person_edit.html", {"person": person})

		person.first_name = first_name
		person.last_name = last_name
		person.gender = gender
		person.date_of_birth = date_of_birth
		person.email = email
		person.phone = phone
		person.address = address
		person.save(update_fields=["first_name", "last_name", "gender", "date_of_birth", "email", "phone", "address", "updated_at"])

		log(request.user, "update", ActivityLog.CAT_MEMBER, f"Profile updated for {person.first_name} {person.last_name}.")
		messages.success(request, f"Profile for {person} updated successfully.")
		referrer = request.POST.get("referrer", "")
		if referrer:
			return redirect(referrer)
		return redirect("admin_member_list")

	return render(request, "admin/person_edit.html", {"person": person})


@login_required
@staff_required
def member_delete(request, person_id):
	"""Deleting always goes through the delete review page."""
	return redirect("admin_delete_review", kind="member", pk=person_id)


@login_required
@staff_required
def admin_member_bulk_action(request):
	if request.method != "POST":
		raise Http404

	action = request.POST.get("bulk_action", "").strip().lower()
	selected_ids = request.POST.getlist("selected_ids")
	if not selected_ids:
		messages.error(request, "Select at least one member for bulk action.")
		return redirect("admin_member_list")

	members = Person.objects.select_related("member_account").filter(id__in=selected_ids, is_member=True)
	if not members.exists():
		messages.error(request, "No valid members selected.")
		return redirect("admin_member_list")

	if action == "activate":
		count = 0
		for person in members:
			if not person.is_active:
				person.is_active = True
				person.save(update_fields=["is_active", "updated_at"])
				member_account = getattr(person, "member_account", None)
				if member_account and member_account.user:
					member_account.user.is_active = True
					member_account.user.save(update_fields=["is_active"])
				count += 1
		messages.success(request, f"{count} member(s) activated.")
		return redirect("admin_member_list")

	if action == "deactivate":
		count = 0
		for person in members:
			if person.is_active:
				person.is_active = False
				person.save(update_fields=["is_active", "updated_at"])
				member_account = getattr(person, "member_account", None)
				if member_account and member_account.user:
					member_account.user.is_active = False
					member_account.user.save(update_fields=["is_active"])
				count += 1
		messages.success(request, f"{count} member(s) deactivated.")
		return redirect("admin_member_list")

	if action == "delete":
		messages.error(request, "Members are deleted one at a time, from each member's Delete review page. Use Deactivate to remove several at once.")
		return redirect("admin_member_list")

	if action == "export_excel":
		response = HttpResponse(content_type="application/vnd.ms-excel")
		response["Content-Disposition"] = 'attachment; filename="members_export.xls"'
		writer = csv.writer(response, delimiter="\t")
		writer.writerow(["Name", "Email", "Phone", "Status", "Linked Username"])
		for person in members.order_by("last_name", "first_name"):
			member_account = getattr(person, "member_account", None)
			linked_username = member_account.user.username if member_account and member_account.user else "-"
			writer.writerow([str(person), person.email, format_phone(person.phone), "Active" if person.is_active else "Inactive", linked_username])
		return response

	if action == "export_pdf":
		response = HttpResponse(content_type="application/pdf")
		response["Content-Disposition"] = 'attachment; filename="members_export.pdf"'
		pdf = canvas.Canvas(response, pagesize=A4)
		width, height = A4
		y = height - 40
		pdf.setFont("Helvetica-Bold", 13)
		pdf.drawString(40, y, "Members Export")
		y -= 18
		pdf.setFont("Helvetica", 9)
		pdf.drawString(40, y, f"Generated On: {timezone.localdate().isoformat()}")
		y -= 18
		pdf.setFont("Helvetica-Bold", 9)
		pdf.drawString(40, y, "Name")
		pdf.drawString(200, y, "Status")
		pdf.drawString(260, y, "Email")
		y -= 12
		pdf.line(40, y, width - 40, y)
		y -= 12
		pdf.setFont("Helvetica", 8)
		for person in members.order_by("last_name", "first_name"):
			if y < 50:
				pdf.showPage()
				y = height - 40
				pdf.setFont("Helvetica", 8)
				pdf.drawString(40, y, "Name")
				pdf.drawString(200, y, "Status")
				pdf.drawString(260, y, "Email")
				y -= 12
				pdf.line(40, y, width - 40, y)
				y -= 12
				pdf.setFont("Helvetica", 8)
			email = person.email or "-"
			if len(email) > 48:
				email = f"{email[:45]}..."
			pdf.drawString(40, y, str(person))
			pdf.drawString(200, y, "Active" if person.is_active else "Inactive")
			pdf.drawString(260, y, email)
			y -= 11
		pdf.save()
		return response

	messages.error(request, "Select a valid bulk action.")
	return redirect("admin_member_list")


@method_decorator([login_required, staff_required], name="dispatch")
class BaptismListView(TemplateView):
	template_name = "admin/baptism_list.html"

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		query = self.request.GET.get("q", "").strip()
		status = self.request.GET.get("status", "")
		sort = self.request.GET.get("sort", "person")
		dir = self.request.GET.get("dir", "asc")
		baptisms = Baptism.objects.select_related("person").all()
		if query:
			baptisms = baptisms.filter(Q(person__first_name__icontains=query) | Q(person__last_name__icontains=query))
		if status:
			baptisms = baptisms.filter(status=status)
		sort_map = {
			"person": "person__first_name",
			"status": "status",
			"date": "baptism_date",
			"officiant": "officiant",
		}
		order_field = sort_map.get(sort, "person__first_name")
		if dir == "desc":
			order_field = f"-{order_field}"
		baptisms = baptisms.order_by(order_field)
		paginator = Paginator(baptisms, 10)
		context["page_obj"] = paginator.get_page(self.request.GET.get("page"))
		context["q"] = query
		context["status"] = status
		context["sort"] = sort
		context["dir"] = dir
		context["status_choices"] = SacramentStatus.CHOICES
		context["page_query"] = _query_without_page(self.request)
		return context


@login_required
@staff_required
def admin_baptism_create(request):
	"""Register a walk-in baptism: someone found with the search, or a new profile typed in."""
	post = request.POST
	chosen = _pick_by_id(post.get("person_id", "").strip(), Person.objects.filter(is_active=True)) \
		if request.method == "POST" else None
	context = {"chosen_person": chosen, "form": post if request.method == "POST" else {},
			   "minimum_age": Baptism.MINIMUM_AGE}

	def fail(message):
		messages.error(request, message)
		return render(request, "admin/baptism_form.html", context)

	if request.method == "POST":
		person = chosen
		if post.get("person_id", "").strip() and person is None:
			return fail("The person you chose could not be found. Search for them again.")
		if person is None:
			first_name = post.get("first_name", "").strip()
			last_name = post.get("last_name", "").strip()
			gender = post.get("gender", "").strip()
			dob_raw = post.get("date_of_birth", "")
			phone = post.get("phone", "").strip()
			email = post.get("email", "").strip()
			if not first_name and not last_name and not gender and not dob_raw:
				return fail("Search for an existing person, or enter the details of someone new.")
			dob, dob_error = _parse_date(dob_raw, "Date of birth")
			if not first_name or not last_name or not gender or dob_error:
				return fail(dob_error or "First name, last name, gender, and date of birth are required.")
			if dob > timezone.localdate():
				return fail("Date of birth cannot be in the future.")
			age_error = _baptism_age_error(Person(first_name=first_name, last_name=last_name, date_of_birth=dob),
										   timezone.localdate())
			if age_error:
				return fail(age_error)
			contact_error = _validate_email_value(email) or _validate_phone(phone) or _contact_taken(phone=phone, email=email)
			if contact_error:
				return fail(contact_error)
			existing = Person.objects.filter(first_name__iexact=first_name, last_name__iexact=last_name,
											 date_of_birth=dob).first()
			if existing:
				return fail(f"{existing} (born {dob:%d %b %Y}) is already in the system. "
							"Search for them under Existing Person instead of adding them again.")
			person = Person(first_name=first_name, last_name=last_name, gender=gender, date_of_birth=dob,
							phone=phone, email=email, address=post.get("address", "").strip(),
							is_member=False, is_active=True)
		elif Baptism.objects.filter(person=person).exists():
			return fail(f"{person} already has a baptism record.")
		else:
			age_error = _baptism_age_error(person, timezone.localdate())
			if age_error:
				return fail(age_error)

		admin_comment = post.get("admin_comment", "").strip()
		with transaction.atomic():
			if person._state.adding:
				person.save()
			baptism = Baptism.objects.create(person=person, status=SacramentStatus.PENDING, admin_comment=admin_comment)
			BaptismStatusHistory.record(baptism, request.user, "create", "", admin_comment)
		log(request.user, "create", ActivityLog.CAT_BAPTISM, f"Baptism registration created for {person.first_name} {person.last_name}.")
		messages.success(request, "Baptism registration created successfully.")
		return redirect("admin_baptism_list")

	return render(request, "admin/baptism_form.html", context)


def _baptism_date_reached(baptism):
	return bool(baptism.baptism_date) and baptism.baptism_date <= timezone.localdate()


# A certificate can be printed at any stage, except for a request that was turned down or called off.
CERTIFICATE_CLOSED_STATUSES = {SacramentStatus.REJECTED, SacramentStatus.CANCELLED}


def _certificate_gaps(record):
	"""What is still missing before the record is complete; shown next to the certificate buttons, never blocking."""
	today = timezone.localdate()
	gaps = []
	if isinstance(record, Wedding):
		day, done, done_label = record.wedding_date, record.status == SacramentStatus.MARRIED, "marked as married"
		if record.status == SacramentStatus.APPROVED:
			gaps.append("Not scheduled yet")
		if not record.civil_marriage_recorded:
			gaps.append("Civil marriage (date and certificate) not recorded")
		if not record.counselling_completed:
			gaps.append("Counselling not signed off")
	else:
		day = record.baptism_date if isinstance(record, Baptism) else record.dedication_date
		done, done_label = record.status == SacramentStatus.COMPLETED, "marked completed"
		if record.status in (SacramentStatus.PENDING, SacramentStatus.APPROVED):
			gaps.append("Not approved yet" if record.status == SacramentStatus.PENDING else "Not scheduled yet")
	if not day:
		gaps.insert(0, "No service date set")
	elif day > today and not done:
		gaps.insert(0, f"Service date ({day:%d %b %Y}) not reached yet")
	if not record.officiant_display:
		gaps.append("No officiant assigned")
	if not done:
		gaps.append(f"Not {done_label} yet, so there is no register number on the certificate")
	return gaps


@login_required
@staff_required
def admin_baptism_review(request, baptism_id):
	baptism = get_object_or_404(Baptism.objects.select_related("person", "officiant_obj"), id=baptism_id)
	officiants = _active_officiants()
	baptism_slots = AvailableSlot.objects.filter(
		activity_type=AvailableSlot.ACTIVITY_BAPTISM,
		is_available=True,
		date__gte=timezone.localdate(),
	).order_by("date", "time")
	if request.method == "POST":
		action = request.POST.get("action")
		comment = request.POST.get("admin_comment", "").strip()
		officiant_obj = _resolve_selected_officiant(request.POST.get("officiant_id", "").strip())
		slot_id = request.POST.get("available_slot", "").strip()
		previous_status = baptism.status
		previous_date = baptism.baptism_date
		previous_time = _slot_time(baptism)
		previous_officiant = baptism.officiant_obj

		if action == "update_details":
			if baptism.status == SacramentStatus.CANCELLED:
				messages.error(request, "Details of a cancelled baptism cannot be changed.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			baptism.location = request.POST.get("location", "").strip()[:200]
			baptism.witnesses = request.POST.get("witnesses", "").strip()
			baptism.preparation_completed = request.POST.get("preparation_completed") == "on"
			baptism.save(update_fields=["location", "witnesses", "preparation_completed", "updated_at"])
			BaptismStatusHistory.record(baptism, request.user, "update_details", previous_status)
			log(request.user, "update", ActivityLog.CAT_BAPTISM, f"Baptism details updated for {baptism.person.first_name} {baptism.person.last_name}.")
			messages.success(request, "Baptism details saved.")
			return redirect("admin_baptism_review", baptism_id=baptism.id)

		if action == "approve":
			if baptism.status not in APPROVABLE_STATUSES:
				messages.error(request, "Only pending, declined or cancelled requests can be approved.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			age_error = _baptism_age_error(baptism.person, timezone.localdate())
			if age_error:
				messages.error(request, age_error)
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			if not baptism.preparation_completed and request.POST.get("preparation_completed") == "on":
				baptism.preparation_completed = True  # ticked next to the Approve button
			if not baptism.preparation_completed:
				messages.error(request, "Mark baptism preparation as completed before approving.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			baptism.status = SacramentStatus.APPROVED

		elif action == "reject":
			if baptism.status not in DECLINABLE_STATUSES:
				messages.error(request, "Only pending, approved or scheduled requests can be declined.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			if not comment:
				messages.error(request, "Rejection reason is required.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			baptism.available_slot = None
			baptism.baptism_date = None
			baptism.status = SacramentStatus.REJECTED

		elif action == "cancel":
			if baptism.status not in BAPTISM_CANCELLABLE_STATUSES:
				messages.error(request, "Only pending, approved or scheduled baptisms can be cancelled.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			if not comment:
				messages.error(request, "Cancellation reason is required.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			# Baptism dates are shared, so the slot itself stays open for others.
			baptism.available_slot = None
			baptism.status = SacramentStatus.CANCELLED
			baptism.baptism_date = None

		elif action == "schedule":
			if baptism.status not in {SacramentStatus.APPROVED, SacramentStatus.SCHEDULED}:
				messages.error(request, "Only approved or scheduled baptisms can be (re)scheduled.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			if not slot_id:
				messages.error(request, "Select an available baptism slot.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			try:
				selected_slot = baptism_slots.filter(id=slot_id).first()
			except (ValueError, ValidationError):
				selected_slot = None
			if selected_slot is None:
				messages.error(request, "Invalid or closed slot selected.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			age_error = _baptism_age_error(baptism.person, selected_slot.date, "on that date")
			if age_error:
				messages.error(request, age_error)
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			if not officiant_obj:
				messages.error(request, "Select an officiant from the officiants database.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			if previous_status == SacramentStatus.SCHEDULED:
				if selected_slot.id == baptism.available_slot_id and officiant_obj == previous_officiant:
					messages.info(request, "That is already the date and officiant. Nothing was changed.")
					return redirect("admin_baptism_review", baptism_id=baptism.id)
				action = "reschedule"
			if _officiant_blocked(request, officiant_obj, selected_slot.date, selected_slot.time, exclude=baptism,
								  shared_slot=selected_slot):
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			# Baptism dates have no capacity limit: the slot is not locked.
			baptism.available_slot = selected_slot
			baptism.baptism_date = selected_slot.date
			baptism.officiant_obj = officiant_obj
			baptism.officiant = str(officiant_obj)
			baptism.status = SacramentStatus.SCHEDULED

		elif action == "complete":
			if baptism.status != SacramentStatus.SCHEDULED:
				messages.error(request, "Only scheduled requests can be marked completed.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			if not _baptism_date_reached(baptism):
				messages.error(request, "A baptism can only be marked completed on or after its baptism date.")
				return redirect("admin_baptism_review", baptism_id=baptism.id)
			baptism.status = SacramentStatus.COMPLETED

		else:
			messages.error(request, "Invalid action.")
			return redirect("admin_baptism_review", baptism_id=baptism.id)
		if comment:
			baptism.admin_comment = comment
		baptism.save()
		BaptismStatusHistory.record(baptism, request.user, action, previous_status, comment)
		notifications.send_baptism_status(baptism, action)
		_bdate = baptism.baptism_date.strftime("%d %B %Y") if baptism.baptism_date else "a date to be confirmed"
		_bmsg = {
			"approve": "Your baptism request has been approved.",
			"reject": f"Your baptism request was not approved.{' ' + baptism.admin_comment if baptism.admin_comment else ''}",
			"cancel": f"Your baptism request has been cancelled. {baptism.admin_comment}",
			"schedule": f"Your baptism has been scheduled for {_bdate}.",
			"reschedule": f"Your baptism has been moved to {_bdate}.",
			"complete": "Your baptism has been marked as completed.",
		}.get(action, "Your baptism status has been updated.")
		notify_member(baptism.person, MemberNotification.CAT_BAPTISM, _bmsg)
		_tell_officiants_of_change(
			action, previous_status, f"the baptism of {baptism.person}", "Baptism",
			previous_officiant, baptism.officiant_obj, (previous_date, previous_time),
			(baptism.baptism_date, _slot_time(baptism)), comment,
		)
		log(request.user, action, ActivityLog.CAT_BAPTISM, f"Baptism for {baptism.person.first_name} {baptism.person.last_name} marked {action}.")
		messages.success(request, "Baptism request updated.")
		return redirect("admin_baptism_review", baptism_id=baptism.id)
	latest_certificate = (
		Certificate.objects.filter(
			service_type=Certificate.BAPTISM,
			object_id=baptism.id,
		)
		.exclude(certificate_file="")
		.order_by("-is_valid", "-issued_date", "-created_at")
		.first()
	)
	return render(
		request,
		"admin/baptism_review.html",
		{
			"item": baptism,
			"officiants": officiants,
			"baptism_slots": baptism_slots,
			"latest_certificate": latest_certificate,
			"baptism_date_reached": _baptism_date_reached(baptism),
			"certificate_gaps": _certificate_gaps(baptism),
			"approve_block": _baptism_age_error(baptism.person, timezone.localdate())
			if baptism.status in APPROVABLE_STATUSES else None,
			"history": baptism.history.select_related("actor")[:50],
		},
	)


def _has_valid_certificate(service_type, record):
	return Certificate.objects.filter(service_type=service_type, object_id=record.id, is_valid=True).exists()


def _announce_certificate(certificate, people, about, category):
	"""Tell the people on a record, by email and in the portal, that its certificate was issued (first time only)."""
	people = [person for person in people if person is not None]
	notifications.send_certificate_ready(certificate, people, about)
	seen = set()
	for person in people:
		if person.id not in seen:
			seen.add(person.id)
			notify_member(person, category, f"The {about} is ready ({certificate.certificate_number}).")


@login_required
@staff_required
def admin_generate_baptism_certificate(request, baptism_id):
	baptism = get_object_or_404(Baptism, id=baptism_id)
	if request.method != "POST":
		raise Http404
	if baptism.status in CERTIFICATE_CLOSED_STATUSES:
		messages.error(request, f"No certificate can be issued for a {baptism.status.lower()} baptism.")
		return redirect("admin_baptism_review", baptism_id=baptism.id)
	previous_status = baptism.status
	first_certificate = not _has_valid_certificate(Certificate.BAPTISM, baptism)
	certificate = generate_baptism_certificate(baptism, design_template=BAPTISM_FIXED_DESIGN_TEMPLATE)
	if first_certificate:
		_announce_certificate(certificate, [baptism.person], f"baptism certificate of {baptism.person}",
							  MemberNotification.CAT_BAPTISM)
	BaptismStatusHistory.record(baptism, request.user, "generate_certificate", previous_status)
	log(request.user, "generate", ActivityLog.CAT_CERTIFICATE, f"Baptism certificate generated for {baptism.person.first_name} {baptism.person.last_name}.")
	messages.success(request, "Baptism certificate generated.")
	return redirect("admin_baptism_review", baptism_id=baptism.id)


@login_required
@staff_required
def admin_preview_baptism_certificate(request, baptism_id):
	baptism = get_object_or_404(Baptism, id=baptism_id)
	if request.method != "POST":
		raise Http404
	pdf_data = render_baptism_preview_pdf(baptism, design_template=BAPTISM_FIXED_DESIGN_TEMPLATE)
	response = HttpResponse(pdf_data, content_type="application/pdf")
	response["Content-Disposition"] = f'inline; filename="baptism-preview-{baptism.id}.pdf"'
	return response


@login_required
@staff_required
def admin_baptism_cancel(request, baptism_id):
	if request.method != "POST":
		raise Http404
	baptism = get_object_or_404(Baptism, id=baptism_id)
	if baptism.status not in BAPTISM_CANCELLABLE_STATUSES:
		messages.error(request, "Only pending, approved or scheduled baptisms can be cancelled.")
		return redirect("admin_baptism_list")
	comment = request.POST.get("admin_comment", "").strip()
	if not comment:
		messages.error(request, "Cancellation reason is required.")
		return redirect("admin_baptism_list")
	previous_status = baptism.status
	previous_date = baptism.baptism_date
	# Baptism dates are shared, so the slot itself stays open for others.
	baptism.available_slot = None
	baptism.status = SacramentStatus.CANCELLED
	baptism.baptism_date = None
	baptism.admin_comment = comment
	baptism.save(update_fields=["status", "available_slot", "baptism_date", "admin_comment", "updated_at"])
	BaptismStatusHistory.record(baptism, request.user, "cancel", previous_status, comment)
	log(request.user, "cancel", ActivityLog.CAT_BAPTISM, f"Baptism for {baptism.person.first_name} {baptism.person.last_name} marked cancel.")
	notifications.send_baptism_status(baptism, "cancel")
	notify_member(baptism.person, MemberNotification.CAT_BAPTISM, f"Your baptism request was cancelled. {comment}")
	if previous_status == SacramentStatus.SCHEDULED:
		_tell_officiant(baptism.officiant_obj, "Baptism cancelled",
			f"The baptism of {baptism.person} on {_when(previous_date)} was cancelled. {comment}")
	messages.success(request, f"Baptism for {baptism.person} has been cancelled.")
	return redirect("admin_baptism_list")


@login_required
@staff_required
def admin_baptism_delete(request, baptism_id):
	"""Deleting always goes through the delete review page."""
	return redirect("admin_delete_review", kind="baptism", pk=baptism_id)


# ---------------------------------------------------------------------------
# Baby dedication: shared rules
# ---------------------------------------------------------------------------

DEDICATION_OPEN_STATUSES = {SacramentStatus.PENDING, SacramentStatus.APPROVED, SacramentStatus.SCHEDULED}
# A child with one of these dedications cannot be put forward again.
DEDICATION_BLOCKING_STATUSES = DEDICATION_OPEN_STATUSES | {SacramentStatus.COMPLETED}
SINGLE_PARENT_REASON_MIN_LENGTH = 5


def _dedication_date_reached(dedication):
	return bool(dedication.dedication_date) and dedication.dedication_date <= timezone.localdate()


def _years_old(date_of_birth, day):
	return day.year - date_of_birth.year - ((day.month, day.day) < (date_of_birth.month, date_of_birth.day))


def _baptism_age_error(person, on_day, when="today"):
	"""Baptism is for people Baptism.MINIMUM_AGE years old or older. Returns an error message or None."""
	if person.date_of_birth is None:
		return f"{person}'s date of birth is not recorded. Add it first: baptism is for people {Baptism.MINIMUM_AGE} or older."
	age = _years_old(person.date_of_birth, on_day)
	if age < Baptism.MINIMUM_AGE:
		return (f"Baptism is for people {Baptism.MINIMUM_AGE} years old or older. "
				f"{person} is {age} years old {when}.")
	return None


def _child_age_error(date_of_birth, on_day, when="today"):
	"""Children are dedicated at BabyDedication.MAX_CHILD_AGE years old or younger."""
	if date_of_birth is None:
		return "The child's date of birth is required."
	if date_of_birth > timezone.localdate():
		return "Child date of birth cannot be in the future."
	age = _years_old(date_of_birth, on_day)
	if age > BabyDedication.MAX_CHILD_AGE:
		return (
			f"Children are dedicated at {BabyDedication.MAX_CHILD_AGE} years old or younger. "
			f"This child is {age} {when}."
		)
	return None


def _dedication_parent_errors(father, mother, single_parent_reason, child=None, child_dob=None):
	"""Check the parents named on a dedication. Returns an error message or None."""
	if father is None and mother is None:
		return "A dedication needs at least one parent."
	if father is not None and mother is not None and father.pk == mother.pk and not father._state.adding:
		return "The father and mother must be different people."
	for parent, role, wrong_gender in ((father, "father", "Female"), (mother, "mother", "Male")):
		if parent is None:
			continue
		if child is not None and not child._state.adding and not parent._state.adding and parent.pk == child.pk:
			return "A child cannot be named as their own parent."
		if parent.is_child_profile:
			return f"{parent} is a child profile and cannot be the {role}."
		if parent.gender == wrong_gender:
			return f"The {role} cannot be {wrong_gender.lower()}: {parent} is recorded as {parent.gender.lower()}."
	if (father is None or mother is None) and len(single_parent_reason.strip()) < SINGLE_PARENT_REASON_MIN_LENGTH:
		return "Only one parent is named. Give the reason (for example: single mother, father deceased)."
	return None


PARENT_ROLES = {"father": "Male", "mother": "Female"}


def _dedication_parent_from_post(post, role, queryset):
	"""
	The father or mother named on the dedication form: chosen from the search (`{role}_id`) or, when
	`{role}_mode` is "new", typed in because they are not in the system yet (returned unsaved).
	Returns (person or None, error or None). Nothing filled in means that parent is not named.
	"""
	if post.get(f"{role}_mode") != "new":
		person_id = post.get(f"{role}_id", "").strip()
		person = _pick_by_id(person_id, queryset)
		if person_id and person is None:
			return None, f"The {role} you chose could not be found. Search for them again."
		return person, None
	first = post.get(f"{role}_first_name", "").strip()
	last = post.get(f"{role}_last_name", "").strip()
	phone = post.get(f"{role}_phone", "").strip()
	email = post.get(f"{role}_email", "").strip()
	if not any([first, last, phone, email]):
		return None, None
	if not first or not last or not phone:
		return None, f"For a new {role}, enter first name, last name and phone number."
	if email:
		try:
			validate_email(email)
		except ValidationError:
			return None, f"The {role}'s email address is not valid."
	phone_error = _validate_phone(phone)
	if phone_error:
		return None, f"The {role}'s phone: {phone_error}"
	holder = phone_holder(phone)
	if isinstance(holder, Person):
		return None, (f"{holder} already uses this phone number, so they are already in the system. "
					  f"Search for them under {role.title()} instead of adding them again.")
	taken = _contact_taken(phone=phone, email=email, label=f"The {role}'s")
	if taken:
		return None, taken
	return Person(first_name=first, last_name=last, gender=PARENT_ROLES[role], date_of_birth=None,
				  phone=phone, email=email, is_member=False, is_child_profile=False), None


def _same_contact_error(first, second, first_label, second_label):
	"""Two people typed into one form cannot share a phone number or an email address."""
	if first is None or second is None:
		return None
	if first.phone and phone_key(first.phone) == phone_key(second.phone):
		return f"{first_label.capitalize()} and {second_label} cannot have the same phone number."
	if first.email and first.email.lower() == (second.email or "").lower():
		return f"{first_label.capitalize()} and {second_label} cannot have the same email address."
	return None


def _dedication_approve_block(dedication):
	"""Why a pending dedication cannot be approved yet (child too old, family details wrong), or None."""
	age_error = _child_age_error(dedication.child.date_of_birth, timezone.localdate())
	if age_error:
		return age_error
	parent_error = _dedication_parent_errors(
		dedication.father, dedication.mother, dedication.single_parent_reason, child=dedication.child,
	)
	return f"Fix the family details first: {parent_error}" if parent_error else None


def _dedication_conflict(child, exclude_id=None):
	"""An open or completed dedication for this child, if there is one."""
	if child is None or child._state.adding:
		return None
	qs = BabyDedication.objects.filter(child=child, status__in=DEDICATION_BLOCKING_STATUSES)
	if exclude_id:
		qs = qs.exclude(id=exclude_id)
	return qs.first()


def _conflict_message(conflict):
	return f"{conflict.child} already has a dedication that is {conflict.status.lower()}."


def _notify_dedication_parents(dedication, message):
	for parent in dedication.parents:
		notify_member(parent, MemberNotification.CAT_DEDICATION, message)


def _cancel_dedication(dedication, comment):
	if dedication.status == SacramentStatus.SCHEDULED:
		_tell_officiant(dedication.officiant_obj, "Dedication cancelled",
			f"The dedication of {dedication.child} on {_when(dedication.dedication_date)} was cancelled.")
	# Dedication dates are shared, so the slot itself stays open for other families.
	dedication.available_slot = None
	dedication.dedication_date = None
	dedication.status = SacramentStatus.CANCELLED
	dedication.admin_comment = comment
	dedication.save(update_fields=["available_slot", "dedication_date", "status", "admin_comment", "updated_at"])


def _dedication_slots():
	return AvailableSlot.objects.filter(
		activity_type=AvailableSlot.ACTIVITY_DEDICATION,
		is_available=True,
		date__gte=timezone.localdate(),
	).order_by("date", "time")


def _parent_choices():
	adults = Person.objects.filter(is_child_profile=False, is_active=True).order_by("last_name", "first_name")
	return adults.exclude(gender="Female"), adults.exclude(gender="Male")


def _pick_by_id(person_id, queryset=None):
	if not person_id:
		return None
	try:
		return (queryset if queryset is not None else Person.objects.all()).filter(id=person_id).first()
	except (ValueError, ValidationError):
		return None


@login_required
@staff_required
def admin_dedication_cancel(request, dedication_id):
	if request.method != "POST":
		raise Http404
	dedication = get_object_or_404(BabyDedication, id=dedication_id)
	if dedication.status not in DEDICATION_OPEN_STATUSES:
		messages.error(request, "Only pending, approved or scheduled dedications can be cancelled.")
		return redirect("admin_dedication_list")
	comment = request.POST.get("admin_comment", "").strip()
	if not comment:
		messages.error(request, "Cancellation reason is required.")
		return redirect("admin_dedication_list")
	previous_status = dedication.status
	_cancel_dedication(dedication, comment)
	DedicationStatusHistory.record(dedication, request.user, "cancel", previous_status, comment)
	notifications.send_dedication_status(dedication, "cancel")
	_notify_dedication_parents(dedication, f"Your baby dedication request was cancelled. {comment}")
	log(request.user, "cancel", ActivityLog.CAT_DEDICATION, f"Dedication for {dedication.child}: cancel.")
	messages.success(request, f"Dedication for {dedication.child} has been cancelled.")
	return redirect("admin_dedication_list")


@login_required
@staff_required
def admin_dedication_delete(request, dedication_id):
	"""Deleting always goes through the delete review page."""
	return redirect("admin_delete_review", kind="dedication", pk=dedication_id)


@login_required
@staff_required
def admin_wedding_cancel(request, wedding_id):
	if request.method != "POST":
		raise Http404
	wedding = get_object_or_404(Wedding, id=wedding_id)
	if wedding.status not in WEDDING_OPEN_STATUSES:
		messages.error(request, "Only approved or scheduled weddings can be cancelled.")
		return redirect("admin_wedding_list")
	comment = request.POST.get("admin_comment", "").strip()
	if not comment:
		messages.error(request, "Cancellation reason is required.")
		return redirect("admin_wedding_list")
	previous_status = wedding.status
	planned = wedding.wedding_date
	_cancel_wedding(wedding, comment)
	WeddingStatusHistory.record(wedding, request.user, "cancel", previous_status, comment)
	log(request.user, "cancel", ActivityLog.CAT_WEDDING, f"Wedding of {wedding.groom} & {wedding.bride}: cancel.")
	_notify_couple(wedding, f"Your wedding was cancelled. {comment}")
	notifications.send_wedding_cancelled(wedding, comment, planned)
	messages.success(request, f"Wedding for {wedding.groom} & {wedding.bride} has been cancelled.")
	return redirect("admin_wedding_list")


@login_required
@staff_required
def admin_wedding_delete(request, wedding_id):
	"""Deleting always goes through the delete review page."""
	return redirect("admin_delete_review", kind="wedding", pk=wedding_id)


@login_required
@staff_required
def admin_wedding_request_delete(request, request_id):
	"""Deleting always goes through the delete review page."""
	return redirect("admin_delete_review", kind="wedding-request", pk=request_id)


@method_decorator([login_required, staff_required], name="dispatch")
class DedicationListView(TemplateView):
	template_name = "admin/dedication_list.html"

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		query = self.request.GET.get("q", "").strip()
		sort = self.request.GET.get("sort", "child")
		dir = self.request.GET.get("dir", "asc")
		dedications = BabyDedication.objects.select_related("child", "father", "mother")
		if query:
			dedications = dedications.filter(
				Q(child__first_name__icontains=query) | Q(child__last_name__icontains=query) |
				Q(father__first_name__icontains=query) | Q(father__last_name__icontains=query) |
				Q(mother__first_name__icontains=query) | Q(mother__last_name__icontains=query)
			)
		status = self.request.GET.get("status", "").strip()
		if status in dict(SacramentStatus.CHOICES):
			dedications = dedications.filter(status=status)
		context["status"] = status
		sort_map = {
			"child": "child__first_name",
			"father": "father__first_name",
			"mother": "mother__first_name",
			"status": "status",
			"date": "dedication_date",
		}
		order_field = sort_map.get(sort, "child__first_name")
		if dir == "desc":
			order_field = f"-{order_field}"
		dedications = dedications.order_by(order_field)
		paginator = Paginator(dedications, 10)
		context["page_obj"] = paginator.get_page(self.request.GET.get("page"))
		context["q"] = query
		context["sort"] = sort
		context["dir"] = dir
		context["page_query"] = _query_without_page(self.request)
		return context


@login_required
@staff_required
def admin_dedication_create(request):
	"""Register a dedication for a family that came to the office (walk-in)."""
	fathers, mothers = _parent_choices()
	kids = Person.objects.filter(is_child_profile=True, is_active=True).order_by("first_name", "last_name")
	post = request.POST
	is_post = request.method == "POST"
	context = {
		"chosen_child": _pick_by_id(post.get("child_id", "").strip(), kids) if is_post else None,
		"chosen_father": _pick_by_id(post.get("father_id", "").strip(), fathers) if is_post else None,
		"chosen_mother": _pick_by_id(post.get("mother_id", "").strip(), mothers) if is_post else None,
		"form": post, "max_child_age": BabyDedication.MAX_CHILD_AGE,
	}

	def fail(message):
		messages.error(request, message)
		return render(request, "admin/dedication_form.html", context)

	if is_post:
		if post.get("child_mode") == "existing":
			child = _pick_by_id(post.get("child_id", "").strip(), kids)
			if child is None:
				return fail("Select the child from the kids list, or enter a new child.")
		else:
			first = post.get("child_first_name", "").strip()
			last = post.get("child_last_name", "").strip()
			gender = post.get("child_gender", "").strip()
			dob, dob_error = _parse_date(post.get("child_date_of_birth", ""), "Child date of birth")
			if not first or not last or not gender or dob_error:
				return fail(dob_error or "Child first name, last name, gender and date of birth are required.")
			child = Person(first_name=first, last_name=last, gender=gender, date_of_birth=dob,
						   is_member=False, is_child_profile=True)
		age_error = _child_age_error(child.date_of_birth, timezone.localdate())
		if age_error:
			return fail(age_error)
		conflict = _dedication_conflict(child)
		if conflict:
			return fail(_conflict_message(conflict))

		father, parent_error = _dedication_parent_from_post(post, "father", fathers)
		if parent_error:
			return fail(parent_error)
		mother, parent_error = _dedication_parent_from_post(post, "mother", mothers)
		if parent_error:
			return fail(parent_error)
		parent_error = _same_contact_error(father, mother, "the father", "the mother")
		if parent_error:
			return fail(parent_error)
		reason = post.get("single_parent_reason", "").strip()
		parent_error = _dedication_parent_errors(father, mother, reason, child=child)
		if parent_error:
			return fail(parent_error)
		scripture_reference = post.get("scripture_reference", "").strip()
		scripture_text = post.get("scripture_text", "").strip()
		if not scripture_reference or not scripture_text:
			return fail("Scripture reference and verse are required.")

		with transaction.atomic():
			for person in (child, father, mother):
				if person is not None and person._state.adding:
					person.save()
			dedication = BabyDedication.objects.create(
				child=child, father=father, mother=mother,
				single_parent_reason=reason if (father is None or mother is None) else "",
				scripture_reference=scripture_reference, scripture_text=scripture_text,
				request_date=timezone.localdate(), status=SacramentStatus.PENDING,
			)
			DedicationStatusHistory.record(dedication, request.user, "create", "", post.get("admin_comment", "").strip())
		notifications.send_dedication_update(
			dedication, "Baby dedication request registered",
			f"The church office has registered a baby dedication request for {child}. It will be reviewed, and you will "
			"receive an email at each step: approval, the dedication date and the certificate.")
		log(request.user, "create", ActivityLog.CAT_DEDICATION, f"Dedication registered for {child}.")
		messages.success(request, f"Dedication registered for {child}.")
		return redirect("admin_dedication_review", dedication_id=dedication.id)

	context["form"] = {}
	return render(request, "admin/dedication_form.html", context)


@login_required
@staff_required
def admin_dedication_review(request, dedication_id):
	dedication = get_object_or_404(
		BabyDedication.objects.select_related("child", "father", "mother", "officiant_obj"), id=dedication_id,
	)
	here = redirect("admin_dedication_review", dedication_id=dedication.id)
	fathers, mothers = _parent_choices()
	dedication_slots = _dedication_slots()

	if request.method == "POST":
		action = request.POST.get("action")
		comment = request.POST.get("admin_comment", "").strip()
		previous_status = dedication.status
		previous_date = dedication.dedication_date
		previous_time = _slot_time(dedication)
		previous_officiant = dedication.officiant_obj

		if action in {"update_child", "update_request", "update_family"}:
			if dedication.status == SacramentStatus.CANCELLED:
				messages.error(request, "Details of a cancelled dedication cannot be changed.")
				return here

		if action == "update_child":
			first_name = request.POST.get("child_first_name", "").strip()
			last_name = request.POST.get("child_last_name", "").strip()
			gender = request.POST.get("child_gender", "").strip()
			dob, dob_error = _parse_date(request.POST.get("child_date_of_birth", ""), "Child date of birth")
			if not first_name or not last_name or not gender or dob_error:
				messages.error(request, dob_error or "Child first name, last name, gender, and date of birth are required.")
				return here
			age_error = _child_age_error(
				dob, dedication.dedication_date or timezone.localdate(),
				"on the dedication date" if dedication.dedication_date else "today",
			)
			if age_error:
				messages.error(request, age_error)
				return here
			parent_error = _dedication_parent_errors(
				dedication.father, dedication.mother, dedication.single_parent_reason, child_dob=dob,
			)
			if parent_error:
				messages.error(request, parent_error)
				return here
			child = dedication.child
			child.first_name, child.last_name, child.gender, child.date_of_birth = first_name, last_name, gender, dob
			child.is_child_profile = True
			child.save(update_fields=["first_name", "last_name", "gender", "date_of_birth", "is_child_profile", "updated_at"])
			DedicationStatusHistory.record(dedication, request.user, "update_child", previous_status)
			messages.success(request, "Child details updated.")
			return here

		if action == "update_request":
			request_date, request_date_error = _parse_date(request.POST.get("request_date", ""), "Request date")
			scripture_reference = request.POST.get("scripture_reference", "").strip()
			scripture_text = request.POST.get("scripture_text", "").strip()
			if request_date_error:
				messages.error(request, request_date_error)
				return here
			if request_date > timezone.localdate():
				messages.error(request, "Request date cannot be in the future.")
				return here
			if not scripture_reference or not scripture_text:
				messages.error(request, "Scripture reference and verse are required.")
				return here
			dedication.request_date = request_date
			dedication.scripture_reference = scripture_reference
			dedication.scripture_text = scripture_text
			dedication.save(update_fields=["request_date", "scripture_reference", "scripture_text", "updated_at"])
			DedicationStatusHistory.record(dedication, request.user, "update_request", previous_status)
			messages.success(request, "Request details updated.")
			return here

		if action == "update_family":
			father_id = request.POST.get("father_id", "").strip()
			mother_id = request.POST.get("mother_id", "").strip()
			father = _pick_by_id(father_id, fathers)
			mother = _pick_by_id(mother_id, mothers)
			if (father_id and father is None) or (mother_id and mother is None):
				messages.error(request, "Select the parents from the lists.")
				return here
			reason = request.POST.get("single_parent_reason", "").strip()
			parent_error = _dedication_parent_errors(father, mother, reason, child=dedication.child)
			if parent_error:
				messages.error(request, parent_error)
				return here
			dedication.father = father
			dedication.mother = mother
			dedication.single_parent_reason = reason if (father is None or mother is None) else ""
			dedication.save(update_fields=["father", "mother", "single_parent_reason", "updated_at"])
			DedicationStatusHistory.record(dedication, request.user, "update_family", previous_status, dedication.single_parent_reason)
			messages.success(request, "Family details updated.")
			return here

		if action == "approve":
			if dedication.status not in APPROVABLE_STATUSES:
				messages.error(request, "Only pending, declined or cancelled requests can be approved.")
				return here
			conflict = _dedication_conflict(dedication.child, exclude_id=dedication.id)
			if conflict:
				messages.error(request, _conflict_message(conflict))
				return here
			approve_block = _dedication_approve_block(dedication)
			if approve_block:
				messages.error(request, approve_block)
				return here
			dedication.status = SacramentStatus.APPROVED

		elif action == "reject":
			if dedication.status not in DECLINABLE_STATUSES:
				messages.error(request, "Only pending, approved or scheduled requests can be declined.")
				return here
			if not comment:
				messages.error(request, "Rejection reason is required.")
				return here
			dedication.available_slot = None
			dedication.dedication_date = None
			dedication.status = SacramentStatus.REJECTED

		elif action == "cancel":
			if dedication.status not in DEDICATION_OPEN_STATUSES:
				messages.error(request, "Only pending, approved or scheduled dedications can be cancelled.")
				return here
			if not comment:
				messages.error(request, "Cancellation reason is required.")
				return here
			dedication.available_slot = None
			dedication.dedication_date = None
			dedication.status = SacramentStatus.CANCELLED

		elif action == "schedule":
			if dedication.status not in {SacramentStatus.APPROVED, SacramentStatus.SCHEDULED}:
				messages.error(request, "Only approved or scheduled dedications can be (re)scheduled.")
				return here
			slot = _pick_by_id(request.POST.get("available_slot", "").strip(), dedication_slots)
			if slot is None:
				messages.error(request, "Select one of the church's open dedication dates.")
				return here
			officiant_obj = _resolve_selected_officiant(request.POST.get("officiant_id", "").strip())
			if not officiant_obj:
				messages.error(request, "Select an officiant from the officiants database.")
				return here
			age_error = _child_age_error(dedication.child.date_of_birth, slot.date, "on that date")
			if age_error:
				messages.error(request, age_error)
				return here
			if previous_status == SacramentStatus.SCHEDULED:
				if slot.id == dedication.available_slot_id and officiant_obj == previous_officiant:
					messages.info(request, "That is already the date and officiant. Nothing was changed.")
					return here
				action = "reschedule"
			if _officiant_blocked(request, officiant_obj, slot.date, slot.time, exclude=dedication, shared_slot=slot):
				return here
			# Dedication dates are shared by many families: the slot is not locked.
			dedication.available_slot = slot
			dedication.dedication_date = slot.date
			dedication.officiant_obj = officiant_obj
			dedication.officiant = str(officiant_obj)
			dedication.status = SacramentStatus.SCHEDULED

		elif action == "complete":
			if dedication.status != SacramentStatus.SCHEDULED:
				messages.error(request, "Only scheduled dedications can be marked completed.")
				return here
			if not _dedication_date_reached(dedication):
				messages.error(request, "A dedication can only be marked completed on or after its dedication date.")
				return here
			dedication.status = SacramentStatus.COMPLETED

		else:
			messages.error(request, "Invalid action.")
			return here

		if comment:
			dedication.admin_comment = comment
		dedication.save()
		DedicationStatusHistory.record(dedication, request.user, action, previous_status, comment)
		notifications.send_dedication_status(dedication, action)
		when = dedication.dedication_date.strftime("%d %B %Y") if dedication.dedication_date else "a date to be confirmed"
		message = {
			"approve": "Your baby dedication request has been approved. The church will let you know the date.",
			"reject": f"Your baby dedication request was not approved. {comment}",
			"cancel": f"Your baby dedication request was cancelled. {comment}",
			"schedule": f"Your baby dedication has been scheduled for {when}.",
			"reschedule": f"Your baby dedication has been moved to {when}.",
			"complete": "Your baby dedication has been recorded as completed.",
		}[action]
		_notify_dedication_parents(dedication, message.strip())
		_tell_officiants_of_change(
			action, previous_status, f"the dedication of {dedication.child}", "Dedication",
			previous_officiant, dedication.officiant_obj, (previous_date, previous_time),
			(dedication.dedication_date, _slot_time(dedication)), comment,
		)
		log(request.user, action, ActivityLog.CAT_DEDICATION, f"Dedication for {dedication.child}: {action}.")
		messages.success(request, "Dedication request updated.")
		return here

	latest_certificate = (
		Certificate.objects.filter(service_type=Certificate.DEDICATION, object_id=dedication.id)
		.exclude(certificate_file="")
		.order_by("-is_valid", "-issued_date", "-created_at")
		.first()
	)
	return render(
		request,
		"admin/dedication_review.html",
		{
			"item": dedication,
			"officiants": _active_officiants(),
			"fathers": fathers,
			"mothers": mothers,
			"dedication_slots": dedication_slots,
			"latest_certificate": latest_certificate,
			"child_age": _calculate_age(dedication.child.date_of_birth),
			"max_child_age": BabyDedication.MAX_CHILD_AGE,
			"dedication_date_reached": _dedication_date_reached(dedication),
			"certificate_gaps": _certificate_gaps(dedication),
			"approve_block": _dedication_approve_block(dedication) if dedication.status in APPROVABLE_STATUSES else None,
			"dedication_conflict": (
				_dedication_conflict(dedication.child, exclude_id=dedication.id)
				if dedication.status in {SacramentStatus.REJECTED, SacramentStatus.CANCELLED} else None
			),
			"history": dedication.history.select_related("actor")[:50],
		},
	)


@login_required
@staff_required
def admin_generate_dedication_certificate(request, dedication_id):
	dedication = get_object_or_404(BabyDedication, id=dedication_id)
	if request.method != "POST":
		raise Http404
	if dedication.status in CERTIFICATE_CLOSED_STATUSES:
		messages.error(request, f"No certificate can be issued for a {dedication.status.lower()} dedication.")
		return redirect("admin_dedication_review", dedication_id=dedication.id)
	first_certificate = not _has_valid_certificate(Certificate.DEDICATION, dedication)
	certificate = generate_dedication_certificate(dedication, design_template=DEDICATION_FIXED_DESIGN_TEMPLATE)
	if first_certificate:
		_announce_certificate(certificate, [dedication.father, dedication.mother, dedication.requested_by],
							  f"baby dedication certificate of {dedication.child}", MemberNotification.CAT_DEDICATION)
	DedicationStatusHistory.record(dedication, request.user, "generate_certificate", dedication.status)
	log(request.user, "generate", ActivityLog.CAT_CERTIFICATE, f"Dedication certificate generated for {dedication.child}.")
	messages.success(request, "Dedication certificate generated.")
	return redirect("admin_dedication_review", dedication_id=dedication.id)


@login_required
@staff_required
def admin_preview_wedding_certificate(request, wedding_id):
	wedding = get_object_or_404(Wedding, id=wedding_id)
	if request.method != "POST":
		raise Http404
	pdf_data = render_wedding_preview_pdf(wedding, design_template=WEDDING_FIXED_DESIGN_TEMPLATE)
	response = HttpResponse(pdf_data, content_type="application/pdf")
	response["Content-Disposition"] = f'inline; filename="wedding-preview-{wedding.id}.pdf"'
	return response


@login_required
@staff_required
def admin_preview_dedication_certificate(request, dedication_id):
	dedication = get_object_or_404(BabyDedication, id=dedication_id)
	if request.method != "POST":
		raise Http404
	pdf_data = render_dedication_preview_pdf(dedication, design_template=DEDICATION_FIXED_DESIGN_TEMPLATE)
	response = HttpResponse(pdf_data, content_type="application/pdf")
	response["Content-Disposition"] = f'inline; filename="dedication-preview-{dedication.id}.pdf"'
	return response


@method_decorator([login_required, staff_required], name="dispatch")
class WeddingListView(TemplateView):
	template_name = "admin/wedding_list.html"

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		couple_type = self.request.GET.get("couple_type", "all").strip().lower() or "all"
		query = self.request.GET.get("q", "").strip()
		sort = self.request.GET.get("sort", "date")
		dir = self.request.GET.get("dir", "desc")
		weddings = Wedding.objects.select_related("groom", "bride").all()

		if couple_type == "members":
			weddings = weddings.filter(groom__is_member=True, bride__is_member=True)
		elif couple_type == "non_members":
			weddings = weddings.filter(groom__is_member=False, bride__is_member=False)
		elif couple_type == "mixed":
			weddings = weddings.filter(
				(Q(groom__is_member=True, bride__is_member=False) | Q(groom__is_member=False, bride__is_member=True))
			)
		else:
			couple_type = "all"

		if query:
			weddings = weddings.filter(
				Q(groom__first_name__icontains=query) | Q(groom__last_name__icontains=query) |
				Q(bride__first_name__icontains=query) | Q(bride__last_name__icontains=query)
			)

		sort_map = {
			"groom": "groom__first_name",
			"bride": "bride__first_name",
			"date": "wedding_date",
			"status": "status",
		}
		order_field = sort_map.get(sort, "wedding_date")
		if dir == "desc":
			order_field = f"-{order_field}"
		weddings = weddings.order_by(order_field)

		paginator = Paginator(weddings, 10)
		context["page_obj"] = paginator.get_page(self.request.GET.get("page"))
		context["q"] = query
		context["sort"] = sort
		context["dir"] = dir
		context["couple_type"] = couple_type
		context["page_query"] = _query_without_page(self.request)
		context["pending_requests"] = (
			WeddingRequest.objects
			.select_related("submitter", "partner")
			.filter(status=SacramentStatus.PENDING)
			.order_by("-created_at")
		)
		return context


@login_required
@staff_required
def admin_wedding_request_review(request, request_id):
	wrequest = get_object_or_404(WeddingRequest, id=request_id)

	if request.method == "POST":
		action = request.POST.get("action")

		if action == "approve":
			if wrequest.status not in APPROVABLE_STATUSES:
				messages.error(request, "Only pending, declined or cancelled wedding requests can be approved.")
				return redirect("admin_wedding_request_review", request_id=wrequest.id)
			closed_wedding = (
				Wedding.objects.filter(
					wedding_request=wrequest, status__in=(SacramentStatus.CANCELLED, SacramentStatus.REJECTED),
				).order_by("-updated_at").first()
				if wrequest.status != SacramentStatus.PENDING else None
			)
			if closed_wedding is not None:
				# It was approved before: open the same wedding again so its counselling and history are kept.
				errors = _wedding_eligibility_errors(closed_wedding.groom, closed_wedding.bride, exclude_wedding=closed_wedding)
				if errors:
					for error in errors:
						messages.error(request, f"Cannot approve: {error}")
					return redirect("admin_wedding_request_review", request_id=wrequest.id)
				_reopen_wedding(closed_wedding, request.user, request.POST.get("admin_comment", "").strip())
				messages.success(request, "Wedding approved again. Set the date and officiant below.")
				return redirect("admin_wedding_review", wedding_id=closed_wedding.id)
			if wrequest.submitter_role == "groom":
				groom, bride = wrequest.submitter, wrequest.partner
			else:
				groom, bride = wrequest.partner, wrequest.submitter

			if not groom or not bride:
				messages.error(request, "Cannot approve: partner Person record is missing.")
				return redirect("admin_wedding_request_review", request_id=wrequest.id)

			slot = wrequest.available_slot
			errors = _wedding_eligibility_errors(groom, bride, on_date=slot.date if slot else None, exclude_request=wrequest)
			if errors:
				for error in errors:
					messages.error(request, f"Cannot approve: {error}")
				return redirect("admin_wedding_request_review", request_id=wrequest.id)

			with transaction.atomic():
				# A wedding cancelled earlier for this (resubmitted) request stays as history, unlinked.
				Wedding.objects.filter(
					wedding_request=wrequest, status__in=(SacramentStatus.CANCELLED, SacramentStatus.REJECTED),
				).update(wedding_request=None)
				wedding = Wedding(
					groom=groom,
					bride=bride,
					wedding_request=wrequest,
					groom_church_name=wrequest.partner_non_member_data.get("church_name", "") if wrequest.submitter_role == "bride" and not wrequest.partner_is_member else "",
					bride_church_name=wrequest.partner_non_member_data.get("church_name", "") if wrequest.submitter_role == "groom" and not wrequest.partner_is_member else "",
					couple_photo=wrequest.couple_photo,
					groom_health_document=wrequest.submitter_health_document if wrequest.submitter_role == "groom" else wrequest.partner_health_document,
					bride_health_document=wrequest.partner_health_document if wrequest.submitter_role == "groom" else wrequest.submitter_health_document,
					status=SacramentStatus.APPROVED,
				)
				# Reserve the couple's requested slot if it is still free; otherwise the admin picks one.
				slot_note = ""
				if slot and slot.date >= timezone.localdate():
					if _book_wedding_slot(wedding, slot):
						slot_note = " The requested slot is no longer free, so choose a new date below."
				wedding.save()
				WeddingRequest.objects.filter(id=wrequest.id).update(
					status=SacramentStatus.APPROVED,
					updated_at=timezone.now(),
				)
				WeddingStatusHistory.record(wedding, request.user, "approve", "", request.POST.get("admin_comment", "").strip())
			notifications.send_wedding_approved(wrequest)
			notify_member(wrequest.submitter, MemberNotification.CAT_WEDDING,
				"Your wedding request has been approved. Scheduling details will follow.")
			log(request.user, "approve", ActivityLog.CAT_WEDDING,
				f"Wedding request by {wrequest.submitter.first_name} {wrequest.submitter.last_name} approved.")
			messages.success(request, "Wedding request approved. Set the date and officiant below." + slot_note)
			return redirect("admin_wedding_review", wedding_id=wedding.id)

		elif action == "reject":
			if wrequest.status != SacramentStatus.PENDING:
				messages.error(request, "Only pending wedding requests can be rejected.")
				return redirect("admin_wedding_request_review", request_id=wrequest.id)
			comment = request.POST.get("admin_comment", "").strip()
			if not comment:
				messages.error(request, "Rejection reason is required.")
				return redirect("admin_wedding_request_review", request_id=wrequest.id)
			wrequest.status = SacramentStatus.REJECTED
			wrequest.admin_comment = comment
			wrequest.save(update_fields=["status", "admin_comment", "updated_at"])
			notifications.send_wedding_rejected(wrequest)
			_wrej_comment = wrequest.admin_comment
			notify_member(wrequest.submitter, MemberNotification.CAT_WEDDING,
				f"Your wedding request was not approved.{' ' + _wrej_comment if _wrej_comment else ''}")
			log(request.user, "reject", ActivityLog.CAT_WEDDING, f"Wedding request by {wrequest.submitter.first_name} {wrequest.submitter.last_name} rejected.")
			messages.info(request, "Wedding request rejected.")
			return redirect("admin_wedding_list")
		elif action == "cancel":
			comment = request.POST.get("admin_comment", "").strip()
			if not comment:
				messages.error(request, "Cancellation reason is required.")
				return redirect("admin_wedding_request_review", request_id=wrequest.id)
			if wrequest.status != SacramentStatus.PENDING:
				messages.error(request, "Only pending wedding requests can be cancelled.")
				return redirect("admin_wedding_request_review", request_id=wrequest.id)
			# A pending request never held its slot, so there is nothing to release.
			wrequest.available_slot = None
			wrequest.status = SacramentStatus.CANCELLED
			wrequest.admin_comment = comment
			wrequest.save(update_fields=["status", "available_slot", "admin_comment", "updated_at"])
			notify_member(
				wrequest.submitter,
				MemberNotification.CAT_WEDDING,
				f"Your wedding request was cancelled. {comment}",
			)
			notifications.send_wedding_request_cancelled(wrequest, comment)
			log(request.user, "cancel", ActivityLog.CAT_WEDDING,
				f"Wedding request by {wrequest.submitter.first_name} {wrequest.submitter.last_name} cancelled.")
			messages.success(request, "Wedding request cancelled.")
			return redirect("admin_wedding_list")

	return render(request, "admin/wedding_request_review.html", {"item": wrequest})


@method_decorator([login_required, staff_required], name="dispatch")
class OfficiantListView(TemplateView):
	template_name = "admin/officiant_list.html"

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		query = self.request.GET.get("q", "").strip()
		officiants = Officiant.objects.all()
		if query:
			officiants = officiants.filter(Q(name__icontains=query) | Q(title__icontains=query))
		officiants = officiants.select_related("user")
		paginator = Paginator(officiants, 12)
		page_obj = paginator.get_page(self.request.GET.get("page"))
		today = timezone.localdate()
		for officiant in page_obj:
			officiant.upcoming_count = len(assignments_for(officiant, today, today + timedelta(days=30)))
			officiant.next_away = officiant.unavailability.filter(end_date__gte=today).first()
		context["page_obj"] = page_obj
		context["q"] = query
		context["page_query"] = _query_without_page(self.request)
		return context


def _officiant_form_values(request):
	return {
		"title": request.POST.get("title", "").strip()[:80],
		"first_name": request.POST.get("first_name", "").strip()[:75],
		"last_name": request.POST.get("last_name", "").strip()[:75],
		"gender": request.POST.get("gender", "").strip(),
		"phone": request.POST.get("phone", "").strip(),
	}


def _officiant_form_error(values, officiant=None, image=None, image_label="Signature", max_mb=3):
	"""Validation shared by the staff officiant form and the pastor's own profile."""
	if not values["first_name"] or not values["last_name"]:
		return "First name and last name are required."
	if values["gender"] and values["gender"] not in dict(Officiant.GENDER_CHOICES):
		return "Select a valid gender."
	phone_error = _validate_phone(values["phone"]) or _contact_taken(phone=values["phone"], officiant=officiant)
	if phone_error:
		return phone_error
	full_name = f"{values['first_name']} {values['last_name']}"
	others = Officiant.objects.filter(name__iexact=full_name)
	if officiant is not None:
		others = others.exclude(id=officiant.id)
	if others.exists():
		return "An officiant with this name already exists."
	if image:
		if not getattr(image, "content_type", "").startswith("image/"):
			return f"{image_label} must be an image file."
		if image.size > max_mb * 1024 * 1024:
			return f"{image_label} image must be {max_mb}MB or smaller."
	return None


def _apply_officiant_values(officiant, values):
	for field, value in values.items():
		setattr(officiant, field, value)
	if officiant.user_id:
		User.objects.filter(id=officiant.user_id).update(first_name=values["first_name"], last_name=values["last_name"])


def _officiant_form_context(officiant=None, form_data=None):
	return {"officiant": officiant, "form_data": form_data, "title_choices": OFFICIANT_TITLES,
			"gender_choices": Officiant.GENDER_CHOICES}


@login_required
@staff_required
def admin_officiant_detail(request, officiant_id):
	"""An officiant's profile: details, pastor login, what is coming up and what they have officiated."""
	officiant = get_object_or_404(Officiant.objects.select_related("user"), id=officiant_id)
	today = timezone.localdate()
	officiated = {
		"Baptisms": officiant.baptisms.filter(status=SacramentStatus.COMPLETED).count(),
		"Dedications": officiant.dedications.filter(status=SacramentStatus.COMPLETED).count(),
		"Weddings": officiant.weddings.filter(status=SacramentStatus.MARRIED).count(),
		"Counselling sessions": officiant.counselling_sessions.filter(status=CounsellingSession.HELD).count(),
	}
	return render(request, "admin/officiant_detail.html", {
		"officiant": officiant,
		"upcoming": assignments_for(officiant, today),
		"officiated": officiated,
		"counselling": officiant.counselling_weddings.filter(
			status__in=[SacramentStatus.APPROVED, SacramentStatus.SCHEDULED],
		).select_related("groom", "bride").order_by("wedding_date"),
		"away": officiant.unavailability.filter(end_date__gte=today).order_by("start_date"),
	})


@login_required
@staff_required
def admin_officiant_create(request):
	if request.method == "POST":
		values = _officiant_form_values(request)
		signature_image = request.FILES.get("signature_image")
		error = _officiant_form_error(values, image=signature_image)
		if error:
			messages.error(request, error)
			return render(request, "admin/officiant_form.html", _officiant_form_context(form_data=values))
		officiant = Officiant(signature_image=signature_image, is_active=True)
		_apply_officiant_values(officiant, values)
		officiant.save()
		messages.success(request, "Officiant created.")
		return redirect("admin_officiant_list")
	return render(request, "admin/officiant_form.html", _officiant_form_context())


@login_required
@staff_required
def admin_officiant_edit(request, officiant_id):
	officiant = get_object_or_404(Officiant, id=officiant_id)
	if request.method == "POST":
		values = _officiant_form_values(request)
		remove_signature = request.POST.get("remove_signature") == "on"
		signature_image = request.FILES.get("signature_image")
		error = _officiant_form_error(values, officiant=officiant, image=signature_image)
		if error:
			messages.error(request, error)
			return render(request, "admin/officiant_form.html", _officiant_form_context(officiant, values))
		_apply_officiant_values(officiant, values)
		officiant.is_active = request.POST.get("is_active") == "on"
		if remove_signature and officiant.signature_image:
			officiant.signature_image.delete(save=False)
			officiant.signature_image = ""
		if signature_image:
			if officiant.signature_image:
				officiant.signature_image.delete(save=False)
			officiant.signature_image = signature_image
		officiant.save()
		messages.success(request, "Officiant updated.")
		return redirect("admin_officiant_list")
	return render(request, "admin/officiant_form.html", _officiant_form_context(officiant))


@login_required
@staff_required
def admin_officiant_login(request, officiant_id):
	"""Create, disable, re-enable or reset the pastor-portal login of an officiant."""
	if request.method != "POST":
		raise Http404
	officiant = get_object_or_404(Officiant.objects.select_related("user"), id=officiant_id)
	back = redirect("admin_officiant_edit", officiant_id=officiant.id)
	action = request.POST.get("login_action", "")
	user = officiant.user

	if action == "create":
		if user is not None:
			messages.error(request, "This officiant already has a login.")
			return back
		username = request.POST.get("username", "").strip()
		email = request.POST.get("email", "").strip()
		password = request.POST.get("password", "")
		if not username or not password:
			messages.error(request, "Username and a temporary password are required.")
			return back
		identity_error = _login_identity_error(username, email, email_required=True, officiant=officiant)
		if identity_error:
			messages.error(request, identity_error)
			return back
		new_user = User(username=username, email=email, first_name=officiant.first_name,
						last_name=officiant.last_name, is_staff=False)
		try:
			validate_password(password, new_user)
		except ValidationError as exc:
			messages.error(request, " ".join(exc.messages))
			return back
		new_user.set_password(password)
		with transaction.atomic():
			new_user.save()
			officiant.user = new_user
			officiant.save(update_fields=["user", "updated_at"])
		log(request.user, "create", ActivityLog.CAT_AUTH, f"Pastor login '{username}' created for {officiant}.")
		if notifications.send_account_welcome(new_user, password, "pastor"):
			messages.success(request, f"Pastor login created. The username and temporary password were emailed to {new_user.email}.")
		else:
			messages.success(request, f"Pastor login created. Give {officiant} the username '{username}' and the temporary password.")
		return back

	if user is None:
		messages.error(request, "This officiant has no login yet.")
		return back
	if action in ("disable", "enable"):
		user.is_active = action == "enable"
		user.save(update_fields=["is_active"])
		log(request.user, action, ActivityLog.CAT_AUTH, f"Pastor login for {officiant} {action}d.")
		messages.success(request, f"Pastor login {'enabled' if user.is_active else 'disabled'}.")
		return back
	if action == "reset_password":
		password = request.POST.get("password", "")
		try:
			validate_password(password, user)
		except ValidationError as exc:
			messages.error(request, " ".join(exc.messages))
			return back
		user.set_password(password)
		user.save(update_fields=["password"])
		log(request.user, "update", ActivityLog.CAT_AUTH, f"Pastor login password reset for {officiant}.")
		messages.success(request, "Temporary password set. Ask the pastor to change it after signing in.")
		return back
	messages.error(request, "Invalid action.")
	return back


@login_required
@staff_required
def admin_officiant_delete(request, officiant_id):
	"""Deleting always goes through the delete review page."""
	return redirect("admin_delete_review", kind="officiant", pk=officiant_id)


def _active_officiants():
	return Officiant.objects.filter(is_active=True).order_by("name")


def _resolve_selected_officiant(officiant_id):
	if not officiant_id:
		return None
	try:
		return Officiant.objects.get(id=officiant_id, is_active=True)
	except (ValueError, ValidationError, Officiant.DoesNotExist):
		return None


def _officiant_blocked(request, officiant, day, time=None, exclude=None, shared_slot=None):
	"""Show clash warnings for a pastor; returns True (after showing the errors) if they cannot take this on."""
	blockers, warnings = check_officiant(officiant, day, time, exclude, shared_slot=shared_slot)
	for blocker in blockers:
		messages.error(request, blocker)
	if blockers:
		return True
	for warning in warnings:
		messages.warning(request, warning)
	return False


def _slot_time(record):
	return record.available_slot.time if record.available_slot_id else None


def _when(day, time=None):
	if not day:
		return "a date to be confirmed"
	text = day.strftime("%A %d %B %Y")
	if time:
		text += f" at {time:%H:%M}"
	return text


def _tell_officiant(officiant, subject, message):
	"""In-app notification and email to a pastor."""
	if officiant is None:
		return
	notify_officiant(officiant, message)
	notifications.send_officiant_update(officiant, subject, message)


def _tell_officiants_of_change(action, previous_status, title, label, old_officiant, new_officiant, old_when, new_when, comment=""):
	"""Tell the pastors about a baptism or dedication being scheduled, moved, declined or cancelled."""
	if action == "schedule":
		_tell_officiant(new_officiant, f"{label} assignment",
			f"You are officiating {title} on {_when(*new_when)}. Please accept or decline it in your pastor portal.")
	elif action == "reschedule":
		if old_officiant and old_officiant != new_officiant:
			_tell_officiant(old_officiant, f"{label} reassigned",
				f"You are no longer officiating {title} on {_when(*old_when)}.")
			_tell_officiant(new_officiant, f"{label} assignment",
				f"You are officiating {title} on {_when(*new_when)}. Please accept or decline it in your pastor portal.")
		else:
			_tell_officiant(new_officiant, f"{label} moved",
				f"{title[0].upper() + title[1:]} has moved from {_when(*old_when)} to {_when(*new_when)}."
				" Please accept or decline the new date in your pastor portal.")
	elif action in ("cancel", "reject") and previous_status == SacramentStatus.SCHEDULED:
		verb = "cancelled" if action == "cancel" else "declined by the church office"
		_tell_officiant(old_officiant, f"{label} {'cancelled' if action == 'cancel' else 'declined'}",
			f"{title[0].upper() + title[1:]} on {_when(*old_when)} was {verb}. {comment}".strip())


# ---------------------------------------------------------------------------
# Changing the officiant of a scheduled service, and a wedding's counselling pastor
# ---------------------------------------------------------------------------

def _officiated_record(kind, pk):
	"""(record, history model, review URL, date, time, title) for a service a pastor officiates."""
	if kind == "baptism":
		record = get_object_or_404(Baptism.objects.select_related("person", "available_slot", "officiant_obj"), id=pk)
		return record, BaptismStatusHistory, reverse("admin_baptism_review", args=[record.id]), 			record.baptism_date, _slot_time(record), f"the baptism of {record.person}"
	if kind == "dedication":
		record = get_object_or_404(BabyDedication.objects.select_related("child", "available_slot", "officiant_obj"), id=pk)
		return record, DedicationStatusHistory, reverse("admin_dedication_review", args=[record.id]), 			record.dedication_date, _slot_time(record), f"the dedication of {record.child}"
	if kind == "wedding":
		record = get_object_or_404(Wedding.objects.select_related("groom", "bride", "officiant_obj"), id=pk)
		return record, WeddingStatusHistory, reverse("admin_wedding_review", args=[record.id]), 			record.wedding_date, record.wedding_time, f"the wedding of {record.groom} & {record.bride}"
	raise Http404


def _record_history(history_model, record, actor, action, comment=""):
	return history_model.record(record, actor, action, record.status, comment)


@login_required
@staff_required
def admin_assign_officiant(request, kind, pk):
	"""Give a scheduled service a (new) officiant, e.g. after the previous one declined."""
	if request.method != "POST":
		raise Http404
	record, history_model, back_url, day, time, title = _officiated_record(kind, pk)
	if record.status != SacramentStatus.SCHEDULED:
		messages.error(request, "The officiant can only be changed while the service is scheduled.")
		return redirect(back_url)
	officiant = _resolve_selected_officiant(request.POST.get("officiant_id", "").strip())
	if officiant is None:
		messages.error(request, "Select an officiant from the officiants database.")
		return redirect(back_url)
	previous = record.officiant_obj
	if previous == officiant:
		messages.info(request, f"{officiant} is already the officiant.")
		return redirect(back_url)
	shared = record.available_slot if kind in ("baptism", "dedication") else None
	if _officiant_blocked(request, officiant, day, time, exclude=record, shared_slot=shared):
		return redirect(back_url)
	record.officiant_obj = officiant
	record.officiant = str(officiant)
	record.save(update_fields=["officiant_obj", "officiant", "updated_at"])
	change = f"Officiant changed from {previous} to {officiant}." if previous else f"Officiant set to {officiant}."
	_record_history(history_model, record, request.user, "assign_officiant", change)
	log(request.user, "update", ActivityLog.CAT_SYSTEM, f"{title.capitalize()}: {change}")
	_tell_officiant(officiant, "New assignment", f"You are officiating {title} on {_when(day, time)}. Please accept or decline it in your pastor portal.")
	if previous:
		_tell_officiant(previous, "Assignment changed", f"You are no longer officiating {title} on {_when(day, time)}.")
	messages.success(request, change)
	return redirect(back_url)


@login_required
@staff_required
def admin_assign_counselling_pastor(request, wedding_id):
	if request.method != "POST":
		raise Http404
	wedding = get_object_or_404(Wedding.objects.select_related("groom", "bride", "counselling_pastor"), id=wedding_id)
	back = redirect("admin_wedding_review", wedding_id=wedding.id)
	if wedding.status not in WEDDING_OPEN_STATUSES:
		messages.error(request, "The counselling pastor can only be changed before the wedding takes place.")
		return back
	pastor = _resolve_selected_officiant(request.POST.get("officiant_id", "").strip())
	if pastor is None:
		messages.error(request, "Select a pastor from the officiants database.")
		return back
	previous = wedding.counselling_pastor
	if previous == pastor:
		messages.info(request, f"{pastor} is already the counselling pastor.")
		return back
	couple = f"{wedding.groom} & {wedding.bride}"
	with transaction.atomic():
		wedding.counselling_pastor = pastor
		wedding.save(update_fields=["counselling_pastor", "updated_at"])
		# Sessions still to come move to the new pastor; held sessions stay with whoever led them.
		moved = wedding.counselling_sessions.filter(status=CounsellingSession.SCHEDULED).update(officiant=pastor)
	WeddingStatusHistory.record(wedding, request.user, "assign_counselling_pastor", wedding.status,
		f"Counselling pastor changed from {previous} to {pastor}." if previous else f"Counselling pastor set to {pastor}.")
	_tell_officiant(pastor, "Counselling assignment",
		f"You are the counselling pastor for {couple}."
		+ (f" {moved} booked session(s) were moved to you." if moved else " Book their sessions in the pastor portal."))
	if previous:
		_tell_officiant(previous, "Counselling reassigned", f"You are no longer the counselling pastor for {couple}.")
	messages.success(request, f"{pastor} is now the counselling pastor.")
	return back


# ---------------------------------------------------------------------------
# Wedding rules shared by the member and admin flows
# ---------------------------------------------------------------------------

WEDDING_OPEN_STATUSES = (SacramentStatus.APPROVED, SacramentStatus.SCHEDULED)


def _wedding_slots(include_slot=None):
	"""Open, upcoming wedding slots (plus the wedding's current slot, so it stays selectable)."""
	slots = AvailableSlot.objects.filter(
		activity_type=AvailableSlot.ACTIVITY_WEDDING,
		is_available=True,
		date__gte=timezone.localdate(),
	)
	if include_slot is not None:
		slots = AvailableSlot.objects.filter(Q(id__in=slots.values("id")) | Q(id=include_slot.id))
	return slots.order_by("date", "time")


NEW_SLOT_CHOICE = "new"


def _new_wedding_slot_from_post(post):
	"""
	The 'create a new slot' fields of the wedding form, checked like the Scheduling page does.
	Returns (slot, error). The slot is unsaved unless an identical open slot already existed.
	"""
	day, error = _parse_date(post.get("new_slot_date", "").strip(), "New slot date")
	if error:
		return None, error
	if day < timezone.localdate():
		return None, "A new wedding slot cannot be in the past."
	time_text = post.get("new_slot_time", "").strip()
	if not time_text:
		return None, "Give the new wedding slot a time."
	try:
		slot_time = datetime.strptime(time_text, "%H:%M").time()
	except ValueError:
		return None, "Invalid time. Use HH:MM, e.g. 14:00."
	blackout = BlackoutDate.objects.filter(date=day).filter(
		Q(activity_type=BlackoutDate.ACTIVITY_ALL) | Q(activity_type=BlackoutDate.ACTIVITY_WEDDING)
	).first()
	if blackout:
		return None, f"{day:%d %B %Y} is a blackout date{': ' + blackout.reason if blackout.reason else ''}."
	existing = AvailableSlot.objects.filter(
		activity_type=AvailableSlot.ACTIVITY_WEDDING, date=day, time=slot_time,
	).first()
	if existing:
		if existing.is_available:
			return existing, None
		return None, f"A wedding is already booked on {day:%d %B %Y} at {slot_time:%H:%M}."
	return AvailableSlot(activity_type=AvailableSlot.ACTIVITY_WEDDING, date=day, time=slot_time, is_available=True), None


def _resolve_wedding_slot(slot_id, include_slot=None):
	if not slot_id:
		return None
	try:
		return _wedding_slots(include_slot).filter(id=slot_id).first()
	except (ValueError, ValidationError):
		return None


@login_required
@staff_required
def admin_person_search(request):
	"""
	Type-ahead search for people (JSON). Filters: gender; purpose=wedding (adults, with eligibility hints)
	purpose=dedication (children's profiles only, with age and open-dedication hints)
	or purpose=parent (adults not recorded as the other gender) or purpose=baptism (anyone, flags an existing baptism).
	"""
	query = request.GET.get("q", "").strip()
	if len(query) < 2:
		return JsonResponse({"results": []})
	purpose = request.GET.get("purpose", "")
	people = Person.objects.filter(is_active=True)
	if purpose != "baptism":  # a baptism can be for anyone, including an older child in Kids
		people = people.filter(is_child_profile=(purpose == "dedication"))
	gender = request.GET.get("gender", "")
	if purpose == "parent" and gender in ("Male", "Female"):
		# Same rule as the parent lists: anyone not recorded as the other gender.
		people = people.exclude(gender="Female" if gender == "Male" else "Male")
		gender = ""
	for word in query.split()[:4]:
		people = people.filter(
			Q(first_name__icontains=word) | Q(last_name__icontains=word) | _phone_q(word) | Q(email__icontains=word)
		)
	if gender in ("Male", "Female"):
		people = people.filter(gender=gender)
	exclude = request.GET.get("exclude", "")
	if exclude:
		people = people.exclude(id__in=[pk for pk in exclude.split(",") if pk][:5])
	wedding = purpose == "wedding"
	dedication = purpose == "dedication"
	today = timezone.localdate()
	results = []
	for person in people.order_by("last_name", "first_name")[:15]:
		hints = []
		if wedding:
			if is_married(person):
				hints.append("currently married")
			if person.date_of_birth and age_on(person, today) < Wedding.MINIMUM_AGE:
				hints.append(f"under {Wedding.MINIMUM_AGE}")
			if Wedding.objects.filter(Q(groom=person) | Q(bride=person), status__in=WEDDING_OPEN_STATUSES).exists():
				hints.append("wedding in progress")
		if purpose == "baptism":
			if person.date_of_birth and age_on(person, today) < Baptism.MINIMUM_AGE:
				hints.append(f"under {Baptism.MINIMUM_AGE}")
			if Baptism.objects.filter(person=person).exists():
				hints.append("already has a baptism record")
		if dedication:
			if person.date_of_birth and age_on(person, today) > BabyDedication.MAX_CHILD_AGE:
				hints.append(f"older than {BabyDedication.MAX_CHILD_AGE}")
			if BabyDedication.objects.filter(child=person, status__in=DEDICATION_OPEN_STATUSES).exists():
				hints.append("dedication already in progress")
		born = f"born {person.date_of_birth:%d %b %Y}" if dedication and person.date_of_birth else (
			f"born {person.date_of_birth:%Y}" if person.date_of_birth else "")
		results.append({
			"id": str(person.id),
			"name": f"{person.first_name} {person.last_name}",
			"is_member": person.is_member,
			"detail": " · ".join(filter(None, [
				"" if dedication else ("Member" if person.is_member else "Non-member"),
				born,
				format_phone(person.phone),
			])),
			"warning": ", ".join(hints),
		})
	return JsonResponse({"results": results})


def _wedding_eligibility_errors(groom, bride, on_date=None, exclude_wedding=None, exclude_request=None):
	"""Reasons this couple cannot marry on `on_date` (today if unknown). Empty list = eligible."""
	errors = []
	on_date = on_date or timezone.localdate()
	if groom.id == bride.id:
		return ["Groom and bride must be different people."]
	if groom.gender != "Male":
		errors.append(f"{groom} is recorded as {groom.gender or 'unknown gender'}; the groom must be male.")
	if bride.gender != "Female":
		errors.append(f"{bride} is recorded as {bride.gender or 'unknown gender'}; the bride must be female.")
	for person, partner in ((groom, bride), (bride, groom)):
		if _married_to_someone_else(person, partner):
			errors.append(f"{person} is currently married.")
		if not person.date_of_birth:
			errors.append(f"{person}'s date of birth is not recorded. Add it on their profile first: "
						  f"marriage is for people {Wedding.MINIMUM_AGE} or older.")
		elif age_on(person, on_date) < Wedding.MINIMUM_AGE:
			errors.append(
				f"{person} will be under {Wedding.MINIMUM_AGE} on {on_date.strftime('%d %B %Y')}, "
				"the legal minimum age for marriage."
			)
		if person._state.adding:
			continue  # A brand-new partner, not saved yet, has no weddings on record.
		other_weddings = Wedding.objects.filter(
			Q(groom=person) | Q(bride=person), status__in=WEDDING_OPEN_STATUSES,
		)
		if exclude_wedding is not None:
			other_weddings = other_weddings.exclude(id=exclude_wedding.id)
		if exclude_request is not None:
			other_weddings = other_weddings.exclude(wedding_request=exclude_request)
		if other_weddings.exists():
			errors.append(f"{person} already has another wedding in progress.")
	return errors


def _married_to_someone_else(person, partner):
	"""Married, other than to `partner` (a couple's civil marriage comes before the church wedding)."""
	if active_marriage_for(person) is not None:
		return True
	if person.marital_status == "Married":
		recorded_spouse = " ".join((person.spouse_name or "").lower().split())
		return recorded_spouse != " ".join(str(partner).lower().split())
	return False


def _book_wedding_slot(wedding, slot):
	"""Move the wedding to `slot` (one wedding per slot), releasing any slot it held before.
	Returns an error message, or None on success. Call inside transaction.atomic()."""
	locked = AvailableSlot.objects.select_for_update().get(id=slot.id)
	if locked.id != wedding.available_slot_id:
		if not locked.is_available:
			return "That wedding slot has just been taken. Choose another one."
		if wedding.available_slot_id:
			AvailableSlot.objects.filter(id=wedding.available_slot_id).update(is_available=True)
		locked.is_available = False
		locked.save(update_fields=["is_available"])
	wedding.available_slot = locked
	wedding.wedding_date = locked.date
	wedding.wedding_time = locked.time
	return None


def _release_wedding_slot(wedding):
	if wedding.available_slot_id:
		AvailableSlot.objects.filter(id=wedding.available_slot_id).update(is_available=True)
		wedding.available_slot = None


def _apply_marriage_to_people(wedding):
	"""Record each spouse as married to the other."""
	for person, spouse in ((wedding.groom, wedding.bride), (wedding.bride, wedding.groom)):
		person.marital_status = "Married"
		person.spouse_name = str(spouse)
		person.save(update_fields=["marital_status", "spouse_name", "updated_at"])


def _revoke_wedding_certificates(wedding, actor, reason):
	certificates = list(Certificate.objects.filter(
		service_type=Certificate.WEDDING, object_id=wedding.id, is_valid=True,
	))
	for certificate in certificates:
		certificate.is_valid = False
		certificate.revoked_reason = reason[:1000]
		certificate.save(update_fields=["is_valid", "revoked_reason", "updated_at"])
		log(actor, "revoke", ActivityLog.CAT_CERTIFICATE, f"Certificate {certificate.certificate_number} revoked: {reason}"[:400])
	return certificates


def marriage_end_note(wedding):
	"""What a certificate check should say about a marriage that has since ended, or ""."""
	if not wedding or not wedding.marriage_resolution:
		return ""
	when = f" on {wedding.resolution_date:%d %B %Y}" if wedding.resolution_date else ""
	if wedding.marriage_resolution == Wedding.RESOLUTION_ANNULLED:
		return f"Marriage annulled{when}."
	return f"Marriage ended by divorce{when}."


def _end_marriage_for_people(wedding):
	"""After a divorce or annulment, both people are free to marry again."""
	new_status = "Divorced" if wedding.marriage_resolution == Wedding.RESOLUTION_DIVORCED else "Single"
	for person in (wedding.groom, wedding.bride):
		if active_marriage_for(person) is None:
			person.marital_status = new_status
			person.spouse_name = ""
			person.save(update_fields=["marital_status", "spouse_name", "updated_at"])


def _notify_couple(wedding, message):
	for person in (wedding.groom, wedding.bride):
		if person:
			notify_member(person, MemberNotification.CAT_WEDDING, message)


@login_required
@staff_required
def admin_wedding_create(request):
	officiants = _active_officiants()
	form_context = {"officiants": officiants, "wedding_slots": _wedding_slots(), "new_slot_choice": NEW_SLOT_CHOICE,
					"today": timezone.localdate()}

	def _resolve_existing_person(person_id):
		if not person_id:
			return None
		try:
			return Person.objects.get(id=person_id)
		except (ValueError, Person.DoesNotExist):
			return None

	def _create_person_from_manual(prefix):
		first_name = request.POST.get(f"{prefix}_first_name", "").strip()
		last_name = request.POST.get(f"{prefix}_last_name", "").strip()
		gender = "Male" if prefix == "groom" else "Female"  # a groom is always male, a bride always female
		dob_raw = request.POST.get(f"{prefix}_date_of_birth", "")
		phone = request.POST.get(f"{prefix}_phone", "").strip()
		email = request.POST.get(f"{prefix}_email", "").strip()
		address = request.POST.get(f"{prefix}_address", "").strip()
		church_name = request.POST.get(f"{prefix}_church_name", "").strip()

		if not first_name and not last_name and not dob_raw:
			return None, f"Select an existing {prefix} or provide full manual details."

		dob, dob_error = _parse_date(dob_raw, "Date of birth")
		if not first_name or not last_name or not gender or dob_error:
			return None, dob_error or f"{prefix.capitalize()} first name, last name, gender and date of birth are required."
		if dob > timezone.localdate():
			return None, f"{prefix.capitalize()} date of birth cannot be in the future."

		email_error = _validate_email_value(email)
		phone_error = _validate_phone(phone)
		if email_error or phone_error:
			return None, email_error or phone_error
		taken = _contact_taken(phone=phone, email=email, label=f"The {prefix}'s")
		if taken:
			return None, taken

		person = Person.objects.create(
			first_name=first_name,
			last_name=last_name,
			gender=gender,
			date_of_birth=dob,
			phone=phone,
			email=email,
			address=address,
			is_member=False,
			is_active=True,
		)
		return person, None

	if request.method == "POST":
		groom_person_id = request.POST.get("groom_person_id", "").strip()
		bride_person_id = request.POST.get("bride_person_id", "").strip()
		groom_health_document = request.FILES.get("groom_health_document")
		bride_health_document = request.FILES.get("bride_health_document")
		groom_church_name = request.POST.get("groom_church_name", "").strip() or request.POST.get(
			"groom_existing_church_name", ""
		).strip()
		bride_church_name = request.POST.get("bride_church_name", "").strip() or request.POST.get(
			"bride_existing_church_name", ""
		).strip()
		slot_choice = request.POST.get("available_slot", "").strip()
		if slot_choice == NEW_SLOT_CHOICE:
			slot, slot_error = _new_wedding_slot_from_post(request.POST)
			if slot_error:
				messages.error(request, slot_error)
				return render(request, "admin/wedding_form.html", form_context)
		else:
			slot = _resolve_wedding_slot(slot_choice)
		officiant_obj = _resolve_selected_officiant(request.POST.get("officiant_id", "").strip())

		if slot is None or not officiant_obj:
			messages.error(request, "Select an open wedding slot (or create a new one) and an officiant.")
			return render(request, "admin/wedding_form.html", form_context)

		groom = _resolve_existing_person(groom_person_id)
		bride = _resolve_existing_person(bride_person_id)

		if groom is None:
			groom, groom_error = _create_person_from_manual("groom")
			if groom_error:
				messages.error(request, groom_error)
				return render(request, "admin/wedding_form.html", form_context)

		if bride is None:
			bride, bride_error = _create_person_from_manual("bride")
			if bride_error:
				messages.error(request, bride_error)
				return render(request, "admin/wedding_form.html", form_context)

		errors = _wedding_eligibility_errors(groom, bride, on_date=slot.date)
		if errors:
			for error in errors:
				messages.error(request, error)
			return render(request, "admin/wedding_form.html", form_context)

		if not groom.is_member and not groom_church_name:
			messages.error(request, "Provide church name for a non-member groom.")
			return render(request, "admin/wedding_form.html", form_context)
		if not bride.is_member and not bride_church_name:
			messages.error(request, "Provide church name for a non-member bride.")
			return render(request, "admin/wedding_form.html", form_context)

		if groom.is_member:
			groom_church_name = ""
		if bride.is_member:
			bride_church_name = ""

		# Health documents are optional here; they can be added later from the wedding's edit page.
		document_error = (
			(groom_health_document and _validate_health_document(groom_health_document, "Groom"))
			or (bride_health_document and _validate_health_document(bride_health_document, "Bride"))
		)
		if document_error:
			messages.error(request, document_error)
			return render(request, "admin/wedding_form.html", form_context)

		if _officiant_blocked(request, officiant_obj, slot.date, slot.time):
			return render(request, "admin/wedding_form.html", form_context)
		with transaction.atomic():
			wedding = Wedding(
				groom=groom,
				bride=bride,
				groom_church_name=groom_church_name,
				bride_church_name=bride_church_name,
				officiant_obj=officiant_obj,
				officiant=str(officiant_obj),
				counselling_pastor=officiant_obj,
				groom_health_document=groom_health_document,
				bride_health_document=bride_health_document,
				admin_comment=request.POST.get("admin_comment", "").strip(),
				status=SacramentStatus.SCHEDULED,
			)
			if slot._state.adding:
				slot.save()
				log(request.user, "create", ActivityLog.CAT_WEDDING,
					f"Wedding slot created for {slot.date:%d %b %Y} at {slot.time:%H:%M} while recording a wedding.")
			slot_error = _book_wedding_slot(wedding, slot)
			if slot_error:
				messages.error(request, slot_error)
				return render(request, "admin/wedding_form.html", form_context)
			wedding.save()
			WeddingStatusHistory.record(wedding, request.user, "create", "", wedding.admin_comment)
		log(request.user, "create", ActivityLog.CAT_WEDDING, f"Wedding created for {groom} & {bride}.")
		_tell_officiant(officiant_obj, "Wedding assignment",
			f"You are officiating the wedding of {groom} & {bride} on {_when(wedding.wedding_date, wedding.wedding_time)}, "
			"and you are their counselling pastor. Please accept or decline the wedding, and book their counselling sessions, "
			"in the pastor portal.")
		messages.success(request, "Wedding created.")
		return redirect("admin_wedding_review", wedding_id=wedding.id)
	return render(request, "admin/wedding_form.html", form_context)


@login_required
@staff_required
def admin_wedding_review(request, wedding_id):
	wedding = get_object_or_404(
		Wedding.objects.select_related("groom", "bride", "officiant_obj", "available_slot", "wedding_request"),
		id=wedding_id,
	)
	officiants = _active_officiants()
	if request.method == "POST":
		action = request.POST.get("action")
		comment = request.POST.get("admin_comment", "").strip()
		previous_status = wedding.status
		back = redirect("admin_wedding_review", wedding_id=wedding.id)
		member_message = None

		if action == "upload_photo":
			photo = request.FILES.get("couple_photo")
			photo_error = _validate_wedding_photo(photo) if photo else "No file was selected."
			if photo_error:
				messages.error(request, photo_error)
				return back
			wedding.couple_photo = photo
			wedding.save(update_fields=["couple_photo", "updated_at"])
			messages.success(request, "Couple photo uploaded successfully.")
			return back

		if action == "update_details":
			if wedding.status in (SacramentStatus.CANCELLED, SacramentStatus.REJECTED):
				messages.error(request, "Details of a cancelled or declined wedding cannot be changed.")
				return back
			civil_date_raw = request.POST.get("civil_marriage_date", "").strip()
			civil_date = None
			if civil_date_raw:
				civil_date, civil_error = _parse_date(civil_date_raw, "Civil marriage date")
				if civil_error:
					messages.error(request, civil_error)
					return back
				if civil_date > timezone.localdate():
					messages.error(request, "The civil marriage date cannot be in the future.")
					return back
			civil_certificate = request.FILES.get("civil_marriage_certificate")
			if civil_certificate:
				certificate_error = _validate_document(civil_certificate, "The civil marriage certificate")
				if certificate_error:
					messages.error(request, certificate_error)
					return back
			wedding.witnesses = request.POST.get("witnesses", "").strip()
			wedding.civil_marriage_date = civil_date
			if civil_certificate:  # no new file keeps the one already uploaded
				wedding.civil_marriage_certificate = civil_certificate
			wedding.save(update_fields=[
				"witnesses", "civil_marriage_date", "civil_marriage_certificate", "updated_at",
			])
			WeddingStatusHistory.record(wedding, request.user, "update_details", previous_status)
			log(request.user, "update", ActivityLog.CAT_WEDDING, f"Wedding details updated for {wedding.groom} & {wedding.bride}.")
			messages.success(request, "Wedding details saved.")
			return back

		if action == "schedule":
			if wedding.status not in WEDDING_OPEN_STATUSES:
				messages.error(request, "Only approved or scheduled weddings can be (re)scheduled.")
				return back
			slot = _resolve_wedding_slot(request.POST.get("available_slot", "").strip(), include_slot=wedding.available_slot)
			officiant_obj = _resolve_selected_officiant(request.POST.get("officiant_id", "").strip())
			if slot is None:
				messages.error(request, "Select an available wedding slot.")
				return back
			if not officiant_obj:
				messages.error(request, "Select an officiant from the officiants database.")
				return back
			errors = _wedding_eligibility_errors(wedding.groom, wedding.bride, on_date=slot.date, exclude_wedding=wedding)
			if errors:
				for error in errors:
					messages.error(request, error)
				return back
			if _officiant_blocked(request, officiant_obj, slot.date, slot.time, exclude=wedding):
				return back
			previous_officiant = wedding.officiant_obj
			previous_when = _when(wedding.wedding_date, wedding.wedding_time)
			rescheduling = previous_status == SacramentStatus.SCHEDULED
			if rescheduling and slot.id == wedding.available_slot_id and officiant_obj == previous_officiant:
				messages.info(request, "That is already the date and officiant. Nothing was changed.")
				return back
			if rescheduling:
				action = "reschedule"
			new_counsellor = wedding.counselling_pastor_id is None
			with transaction.atomic():
				slot_error = _book_wedding_slot(wedding, slot)
				if slot_error:
					messages.error(request, slot_error)
					return back
				wedding.officiant_obj = officiant_obj
				wedding.officiant = str(officiant_obj)
				wedding.status = SacramentStatus.SCHEDULED
				if new_counsellor:
					wedding.counselling_pastor = officiant_obj
				if comment:
					wedding.admin_comment = comment
				wedding.save()
			when = wedding.wedding_date.strftime("%d %B %Y")
			if wedding.wedding_time:
				when += f" at {wedding.wedding_time.strftime('%H:%M')}"
			notifications.send_wedding_scheduled(wedding, rescheduled=rescheduling)
			member_message = (
				f"Your wedding has been moved to {when}." if rescheduling else f"Your wedding has been scheduled for {when}."
			)
			couple = f"{wedding.groom} & {wedding.bride}"
			if rescheduling and previous_officiant == wedding.officiant_obj:
				_tell_officiant(wedding.officiant_obj, "Wedding moved",
					f"The wedding of {couple} has moved from {previous_when} to {when}."
					" Please accept or decline the new date in your pastor portal.")
			else:
				_tell_officiant(wedding.officiant_obj, "Wedding assignment", f"You are officiating the wedding of {couple} on {when}. Please accept or decline it in your pastor portal.")
			if previous_officiant and previous_officiant != wedding.officiant_obj:
				_tell_officiant(previous_officiant, "Wedding reassigned", f"You are no longer officiating the wedding of {couple}.")
			if new_counsellor:
				_tell_officiant(wedding.counselling_pastor, "Counselling assignment",
					f"You are the counselling pastor for {couple}. Book their sessions in the pastor portal.")

		elif action == "cancel":
			if wedding.status not in WEDDING_OPEN_STATUSES:
				messages.error(request, "Only approved or scheduled weddings can be cancelled.")
				return back
			if not comment:
				messages.error(request, "Cancellation reason is required.")
				return back
			planned = wedding.wedding_date
			_cancel_wedding(wedding, comment)
			member_message = f"Your wedding was cancelled. {comment}"
			notifications.send_wedding_cancelled(wedding, comment, planned)

		elif action == "reject":
			if wedding.status not in WEDDING_OPEN_STATUSES:
				messages.error(request, "Only approved or scheduled weddings can be declined.")
				return back
			if not comment:
				messages.error(request, "A reason for declining is required.")
				return back
			planned = wedding.wedding_date
			_cancel_wedding(wedding, comment, status=SacramentStatus.REJECTED)
			member_message = f"Your wedding request was not approved. {comment}"
			notifications.send_wedding_declined(wedding, comment, planned)

		elif action == "reopen":
			if wedding.status not in (SacramentStatus.CANCELLED, SacramentStatus.REJECTED):
				messages.error(request, "Only a cancelled or declined wedding can be approved again.")
				return back
			errors = _wedding_eligibility_errors(wedding.groom, wedding.bride, exclude_wedding=wedding)
			if errors:
				for error in errors:
					messages.error(request, f"Cannot approve: {error}")
				return back
			_reopen_wedding(wedding, request.user, comment)
			log(request.user, "approve", ActivityLog.CAT_WEDDING, f"Wedding of {wedding.groom} & {wedding.bride}: approved again.")
			messages.success(request, "Wedding approved again. Set the date and officiant below.")
			return back

		elif action == "mark_married":
			if wedding.status != SacramentStatus.SCHEDULED:
				messages.error(request, "Only a scheduled wedding can be marked as married.")
				return back
			missing = []
			if not wedding.wedding_date or wedding.wedding_date > timezone.localdate():
				missing.append("the wedding date has not been reached yet")
			if not wedding.civil_marriage_recorded:
				missing.append("the civil marriage (date and certificate) is not recorded")
			if not wedding.counselling_completed:
				missing.append("pre-marital counselling has not been signed off by the counselling pastor")
			if missing:
				messages.error(request, "Cannot mark as married: " + "; ".join(missing) + ".")
				return back
			if _married_to_someone_else(wedding.groom, wedding.bride) or _married_to_someone_else(wedding.bride, wedding.groom):
				messages.error(request, "Cannot mark as married: one of the partners is already married.")
				return back
			wedding.status = SacramentStatus.MARRIED
			if comment:
				wedding.admin_comment = comment
			wedding.save()
			_apply_marriage_to_people(wedding)
			member_message = "Congratulations! Your marriage has been recorded."
			notifications.send_marriage_recorded(wedding)

		elif action in ("mark_divorced", "mark_annulled"):
			if not wedding.is_active_marriage:
				messages.error(request, "Only an active marriage can be marked as divorced or annulled.")
				return back
			if not comment:
				messages.error(request, "A reason or case reference is required.")
				return back
			wedding.marriage_resolution = (
				Wedding.RESOLUTION_DIVORCED if action == "mark_divorced" else Wedding.RESOLUTION_ANNULLED
			)
			wedding.resolution_date = timezone.localdate()
			wedding.admin_comment = comment
			with transaction.atomic():
				wedding.save()
				_end_marriage_for_people(wedding)
				if action == "mark_annulled":
					# An annulled marriage is treated as never valid, so its certificate must not verify as genuine.
					# A divorce ends a marriage that did happen: the certificate stays valid and verification notes the divorce.
					_revoke_wedding_certificates(
						wedding, request.user, f"Marriage annulled on {wedding.resolution_date:%d %B %Y}: {comment}",
					)

		else:
			messages.error(request, "Invalid action.")
			return back

		WeddingStatusHistory.record(wedding, request.user, action, previous_status, comment)
		log(request.user, action, ActivityLog.CAT_WEDDING, f"Wedding of {wedding.groom} & {wedding.bride}: {action.replace('_', ' ')}.")
		if member_message:
			_notify_couple(wedding, member_message)
		messages.success(request, "Wedding updated.")
		return back

	latest_certificate = (
		Certificate.objects.filter(
			service_type=Certificate.WEDDING,
			object_id=wedding.id,
		)
		.exclude(certificate_file="")
		.order_by("-is_valid", "-issued_date", "-created_at")
		.first()
	)
	today = timezone.localdate()
	return render(
		request,
		"admin/wedding_review.html",
		{
			"item": wedding,
			"officiants": officiants,
			"wedding_slots": _wedding_slots(include_slot=wedding.available_slot),
			"latest_certificate": latest_certificate,
			"date_reached": bool(wedding.wedding_date) and wedding.wedding_date <= today,
			"certificate_gaps": _certificate_gaps(wedding),
			"history": wedding.history.select_related("actor")[:50],
			"counselling_sessions": wedding.counselling_sessions.select_related("officiant"),
			"counselling_signed_off_by": wedding.history.filter(action="counselling_signed_off").select_related("actor").first(),
		},
	)


def _cancel_wedding(wedding, comment, status=SacramentStatus.CANCELLED):
	"""Cancel (or decline) an open wedding, free its slot and close the member's request with it."""
	couple = f"{wedding.groom} & {wedding.bride}"
	verb = "cancelled" if status == SacramentStatus.CANCELLED else "declined by the church office"
	if wedding.officiant_obj_id:
		_tell_officiant(wedding.officiant_obj, f"Wedding {'cancelled' if status == SacramentStatus.CANCELLED else 'declined'}",
			f"The wedding of {couple} on {_when(wedding.wedding_date, wedding.wedding_time)} was {verb}.")
	future_sessions = wedding.counselling_sessions.filter(
		status=CounsellingSession.SCHEDULED, date__gte=timezone.localdate(),
	)
	if wedding.counselling_pastor_id and future_sessions.exists():
		_tell_officiant(wedding.counselling_pastor, "Counselling cancelled",
			f"The wedding of {couple} was {verb}, so their upcoming counselling sessions were cancelled too.")
	with transaction.atomic():
		future_sessions.update(status=CounsellingSession.CANCELLED, updated_at=timezone.now())
		_release_wedding_slot(wedding)
		wedding.status = status
		wedding.wedding_date = None
		wedding.wedding_time = None
		wedding.admin_comment = comment
		wedding.save()
		if wedding.wedding_request_id:
			WeddingRequest.objects.filter(id=wedding.wedding_request_id).update(
				status=status, admin_comment=comment, updated_at=timezone.now(),
			)


def _reopen_wedding(wedding, actor, comment=""):
	"""Approve a cancelled or declined wedding again; the office then sets a new date."""
	previous_status = wedding.status
	with transaction.atomic():
		wedding.status = SacramentStatus.APPROVED
		if comment:
			wedding.admin_comment = comment
		wedding.save()
		if wedding.wedding_request_id:
			WeddingRequest.objects.filter(id=wedding.wedding_request_id).update(
				status=SacramentStatus.APPROVED, updated_at=timezone.now(),
			)
		WeddingStatusHistory.record(wedding, actor, "approve_again", previous_status, comment)
	_notify_couple(wedding, "Your wedding has been approved again. The church office will let you know the new date.")
	notifications.send_wedding_reopened(wedding)


def _validate_wedding_photo(photo):
	if not getattr(photo, "content_type", "").startswith("image/"):
		return "The couple photo must be an image file."
	if photo.size > 5 * 1024 * 1024:
		return "The couple photo must be 5MB or smaller."
	return None


@login_required
@staff_required
def admin_wedding_edit(request, wedding_id):
	"""Edit the couple's supporting details. Date and officiant change through Schedule on the review page."""
	wedding = get_object_or_404(Wedding.objects.select_related("groom", "bride"), id=wedding_id)
	form_context = {"wedding": wedding, "officiants": _active_officiants(), "is_edit": True}
	if wedding.status in (SacramentStatus.CANCELLED, SacramentStatus.REJECTED):
		messages.error(request, f"A {'cancelled' if wedding.status == SacramentStatus.CANCELLED else 'declined'} wedding cannot be edited.")
		return redirect("admin_wedding_review", wedding_id=wedding.id)

	if request.method == "POST":
		groom_church_name = request.POST.get("groom_church_name", "").strip() or request.POST.get(
			"groom_existing_church_name", ""
		).strip()
		bride_church_name = request.POST.get("bride_church_name", "").strip() or request.POST.get(
			"bride_existing_church_name", ""
		).strip()

		if not wedding.groom.is_member and not groom_church_name:
			messages.error(request, "Provide church name for a non-member groom.")
			return render(request, "admin/wedding_form.html", form_context)
		if not wedding.bride.is_member and not bride_church_name:
			messages.error(request, "Provide church name for a non-member bride.")
			return render(request, "admin/wedding_form.html", form_context)

		groom_health = request.FILES.get("groom_health_document")
		bride_health = request.FILES.get("bride_health_document")
		couple_photo = request.FILES.get("couple_photo")
		upload_error = (
			(groom_health and _validate_health_document(groom_health, "Groom"))
			or (bride_health and _validate_health_document(bride_health, "Bride"))
			or (couple_photo and _validate_wedding_photo(couple_photo))
		)
		if upload_error:
			messages.error(request, upload_error)
			return render(request, "admin/wedding_form.html", form_context)
		if groom_health:
			wedding.groom_health_document = groom_health
		if bride_health:
			wedding.bride_health_document = bride_health
		if couple_photo:
			wedding.couple_photo = couple_photo

		wedding.groom_church_name = groom_church_name if not wedding.groom.is_member else ""
		wedding.bride_church_name = bride_church_name if not wedding.bride.is_member else ""
		wedding.admin_comment = request.POST.get("admin_comment", "").strip()
		wedding.save()
		WeddingStatusHistory.record(wedding, request.user, "edit", wedding.status, wedding.admin_comment)
		log(request.user, "update", ActivityLog.CAT_WEDDING, f"Wedding of {wedding.groom} & {wedding.bride} edited.")
		messages.success(request, "Wedding updated successfully.")
		return redirect("admin_wedding_review", wedding_id=wedding.id)

	return render(request, "admin/wedding_form.html", form_context)


@login_required
@staff_required
def admin_generate_wedding_certificate(request, wedding_id):
	wedding = get_object_or_404(Wedding, id=wedding_id)
	if request.method != "POST":
		raise Http404
	if wedding.status in CERTIFICATE_CLOSED_STATUSES:
		messages.error(request, "No marriage certificate can be issued for a cancelled wedding.")
		return redirect("admin_wedding_review", wedding_id=wedding.id)
	if wedding.marriage_resolution == Wedding.RESOLUTION_ANNULLED:
		messages.error(request, "This marriage was annulled, so no marriage certificate can be issued for it.")
		return redirect("admin_wedding_review", wedding_id=wedding.id)
	first_certificate = not _has_valid_certificate(Certificate.WEDDING, wedding)
	certificate = generate_wedding_certificate(wedding, design_template=WEDDING_FIXED_DESIGN_TEMPLATE)
	if first_certificate:
		_announce_certificate(certificate, [wedding.groom, wedding.bride],
							  f"marriage certificate of {wedding.groom} & {wedding.bride}", MemberNotification.CAT_WEDDING)
	WeddingStatusHistory.record(wedding, request.user, "generate_certificate", wedding.status)
	log(request.user, "generate", ActivityLog.CAT_CERTIFICATE, f"Wedding certificate generated for {wedding.groom.first_name} {wedding.groom.last_name} & {wedding.bride.first_name} {wedding.bride.last_name}.")
	messages.success(request, "Wedding certificate generated.")
	return redirect("admin_wedding_review", wedding_id=wedding.id)


@method_decorator([login_required, staff_required], name="dispatch")
class CertificateListView(TemplateView):
	template_name = "admin/certificate_list.html"

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		query = self.request.GET.get("q", "").strip()
		certificates = Certificate.objects.select_related("content_type").order_by("-issued_date")
		if query:
			certificates = certificates.filter(certificate_number__icontains=query)
		paginator = Paginator(certificates, 15)
		context["page_obj"] = paginator.get_page(self.request.GET.get("page"))
		context["q"] = query
		context["page_query"] = _query_without_page(self.request)
		# Authentication result
		auth_number = self.request.GET.get("auth", "").strip()
		context["auth_number"] = auth_number
		context["auth_certificate"] = None
		if auth_number:
			context["auth_certificate"] = Certificate.objects.filter(certificate_number__iexact=auth_number).first()
		context["auth_not_found"] = bool(auth_number and not context["auth_certificate"])
		return context


def _certificate_source_url(certificate):
	"""Get the admin review URL for the sacrament linked to a certificate."""
	linked = certificate.linked_object
	if not linked:
		return None
	if certificate.service_type == Certificate.BAPTISM:
		return reverse("admin_baptism_review", kwargs={"baptism_id": linked.id})
	elif certificate.service_type == Certificate.DEDICATION:
		return reverse("admin_dedication_review", kwargs={"dedication_id": linked.id})
	elif certificate.service_type == Certificate.WEDDING:
		return reverse("admin_wedding_review", kwargs={"wedding_id": linked.id})
	return None


def _certificate_source_name(certificate):
	"""Get the display name for the person/couple linked to a certificate."""
	linked = certificate.linked_object
	if not linked:
		return "-"
	if certificate.service_type == Certificate.BAPTISM:
		return str(linked.person)
	elif certificate.service_type == Certificate.DEDICATION:
		return str(linked.child)
	elif certificate.service_type == Certificate.WEDDING:
		return f"{linked.groom} & {linked.bride}"
	return "-"


@login_required
@staff_required
def admin_certificate_authenticate(request):
	"""Admin-side certificate authentication."""
	if request.method != "POST":
		raise Http404
	certificate_number = request.POST.get("certificate_number", "").strip()
	if not certificate_number:
		messages.error(request, "Enter a certificate number to authenticate.")
		return redirect("admin_certificate_list")
	return redirect(f"{reverse('admin_certificate_list')}?{urlencode({'auth': certificate_number})}")


@login_required
@staff_required
def admin_revoke_certificate(request, certificate_id):
	certificate = get_object_or_404(Certificate, id=certificate_id)
	if request.method != "POST":
		raise Http404
	reason = request.POST.get("reason", "").strip()
	if not reason:
		messages.error(request, "Revocation reason is required.")
		return redirect("admin_certificate_list")
	certificate.is_valid = False
	certificate.revoked_reason = reason
	certificate.save(update_fields=["is_valid", "revoked_reason", "updated_at"])
	log(request.user, "revoke", ActivityLog.CAT_CERTIFICATE, f"Certificate {certificate.certificate_number} revoked: {reason}")
	messages.success(request, "Certificate revoked.")
	return redirect("admin_certificate_list")


@login_required
@staff_required
def admin_calendar(request):
	today = timezone.localdate()
	year = int(request.GET.get("year", today.year))
	month = int(request.GET.get("month", today.month))
	_, total_days = calendar.monthrange(year, month)

	month_rows = list(calendar.Calendar(firstweekday=0).monthdayscalendar(year, month))

	events = []
	for item in Baptism.objects.filter(baptism_date__year=year, baptism_date__month=month):
		events.append({"day": item.baptism_date.day, "label": f"Baptism: {item.person}", "type": "baptism"})
	for item in BabyDedication.objects.filter(dedication_date__year=year, dedication_date__month=month):
		events.append({"day": item.dedication_date.day, "label": f"Dedication: {item.child}", "type": "dedication"})
	for item in Wedding.objects.filter(wedding_date__year=year, wedding_date__month=month).exclude(marriage_resolution=Wedding.RESOLUTION_ANNULLED):
		events.append({"day": item.wedding_date.day, "label": f"Wedding: {item.groom} & {item.bride}", "type": "wedding"})

	return render(
		request,
		"admin/calendar.html",
		{
			"year": year,
			"month": month,
			"month_rows": month_rows,
			"events": events,
			"month_name": calendar.month_name[month],
		},
	)


@login_required
@staff_required
def admin_scheduling(request):
	today = timezone.localdate()
	year = int(request.GET.get("year", today.year))
	month = int(request.GET.get("month", today.month))
	_, total_days = calendar.monthrange(year, month)

	if request.method == "POST":
		action = request.POST.get("action", "")

		if action == "add_slot":
			activity_type = request.POST.get("activity_type", "").strip()
			slot_date, date_error = _parse_date(request.POST.get("date", ""), "Date")
			slot_time_str = request.POST.get("time", "").strip()

			if date_error or not activity_type:
				messages.error(request, date_error or "Activity type and date are required.")
				return redirect("admin_scheduling")
			if slot_date < today:
				messages.error(request, "Past dates cannot be added as available slots.")
				return redirect("admin_scheduling")
			if activity_type not in dict(AvailableSlot.ACTIVITY_CHOICES):
				messages.error(request, "Invalid activity type.")
				return redirect("admin_scheduling")
			if BlackoutDate.objects.filter(
				date=slot_date,
			).filter(Q(activity_type=BlackoutDate.ACTIVITY_ALL) | Q(activity_type=activity_type)).exists():
				messages.error(request, "This date is blocked by a blackout.")
				return redirect("admin_scheduling")

			slot_time = None
			if activity_type == AvailableSlot.ACTIVITY_WEDDING and slot_time_str:
				try:
					slot_time = datetime.strptime(slot_time_str, "%H:%M").time()
				except ValueError:
					messages.error(request, "Invalid time format. Use HH:MM (e.g. 14:00).")
					return redirect("admin_scheduling")

			AvailableSlot.objects.get_or_create(
				activity_type=activity_type,
				date=slot_date,
				time=slot_time,
				defaults={"is_available": True},
			)
			messages.success(request, f"{activity_type} slot created for {slot_date}.")
			return redirect("admin_scheduling")

		elif action == "add_blackout":
			blackout_date, date_error = _parse_date(request.POST.get("date", ""), "Date")
			reason = request.POST.get("reason", "").strip()
			activity_type = request.POST.get("activity_type", "All").strip()

			if date_error:
				messages.error(request, date_error)
				return redirect("admin_scheduling")
			if blackout_date < today:
				messages.error(request, "Past dates cannot be added as blackout dates.")
				return redirect("admin_scheduling")

			BlackoutDate.objects.get_or_create(
				date=blackout_date,
				activity_type=activity_type,
				defaults={"reason": reason},
			)
			messages.success(request, f"Blackout date added for {blackout_date}.")

			# Close the open slots on that date so nobody can pick them.
			covers_all = activity_type == BlackoutDate.ACTIVITY_ALL
			slots = AvailableSlot.objects.filter(date=blackout_date, is_available=True)
			if not covers_all:
				slots = slots.filter(activity_type=activity_type)
			closed = slots.update(is_available=False)
			if closed:
				messages.info(request, f"{closed} open slot(s) on {blackout_date} were closed.")

			# Bookings are left alone, but the admin is told which ones need attention.
			affected = []
			if covers_all or activity_type == BlackoutDate.ACTIVITY_BAPTISM:
				affected += [f"Baptism: {b.person}" for b in Baptism.objects.filter(
					baptism_date=blackout_date, status=SacramentStatus.SCHEDULED).select_related("person")]
			if covers_all or activity_type == BlackoutDate.ACTIVITY_DEDICATION:
				affected += [f"Dedication: {d.child}" for d in BabyDedication.objects.filter(
					dedication_date=blackout_date, status=SacramentStatus.SCHEDULED).select_related("child")]
			if covers_all or activity_type == BlackoutDate.ACTIVITY_WEDDING:
				affected += [f"Wedding: {w.groom} & {w.bride}" for w in Wedding.objects.filter(
					wedding_date=blackout_date,
					status__in=[SacramentStatus.APPROVED, SacramentStatus.SCHEDULED],
				).select_related("groom", "bride")]
			if affected:
				messages.warning(
					request,
					f"{len(affected)} service(s) are already scheduled on {blackout_date} and were not changed: "
					+ "; ".join(affected) + ". Please reschedule or cancel them.",
				)
			return redirect("admin_scheduling")

		elif action == "bulk_create":
			activity_type = request.POST.get("activity_type", "").strip()
			start_date, start_error = _parse_date(request.POST.get("start_date", ""), "Start date")
			end_date, end_error = _parse_date(request.POST.get("end_date", ""), "End date")

			if start_error or end_error or not activity_type:
				messages.error(request, start_error or end_error or "Activity type, start and end dates are required.")
				return redirect("admin_scheduling")
			if start_date > end_date:
				start_date, end_date = end_date, start_date
			if end_date < today:
				messages.error(request, "Past dates cannot be created as available slots.")
				return redirect("admin_scheduling")
			if start_date < today:
				start_date = today

			times = [None]
			if activity_type == AvailableSlot.ACTIVITY_WEDDING:
				times = [time(12, 0), time(14, 0), time(16, 0)]

			created = 0
			current = start_date
			while current <= end_date:
				is_blocked = BlackoutDate.objects.filter(date=current).filter(
					Q(activity_type=BlackoutDate.ACTIVITY_ALL)
					| Q(activity_type=activity_type)
				).exists()
				for slot_time in times:
					if is_blocked:
						continue
					_, was_created = AvailableSlot.objects.get_or_create(
						activity_type=activity_type,
						date=current,
						time=slot_time,
						defaults={"is_available": True},
					)
					if was_created:
						created += 1
				current += timedelta(days=1)

			messages.success(request, f"{created} {activity_type} slot(s) created from {start_date} to {end_date}.")
			return redirect("admin_scheduling")

		elif action == "set_request_status":
			activity_type = request.POST.get("activity_type", "").strip()
			is_open = request.POST.get("is_open") == "open"
			if activity_type not in dict(AvailableSlot.ACTIVITY_CHOICES):
				messages.error(request, "Invalid activity type.")
				return redirect("admin_scheduling")
			config = _service_request_config(activity_type)
			config.is_open = is_open
			config.save(update_fields=["is_open", "updated_at"])
			messages.success(request, f"{activity_type} requests are now {'open' if is_open else 'closed'}.")
			return redirect("admin_scheduling")

		elif action == "toggle_slot":
			slot_id = request.POST.get("slot_id", "").strip()
			try:
				slot = AvailableSlot.objects.get(id=slot_id)
				slot.is_available = not slot.is_available
				slot.save(update_fields=["is_available"])
				messages.success(request, f"Slot {'enabled' if slot.is_available else 'disabled'}.")
			except (ValueError, AvailableSlot.DoesNotExist):
				messages.error(request, "Invalid slot.")
			return redirect("admin_scheduling")

		elif action == "delete_blackout":
			blackout_id = request.POST.get("blackout_id", "").strip()
			try:
				BlackoutDate.objects.get(id=blackout_id).delete()
				messages.success(request, "Blackout date removed.")
			except (ValueError, BlackoutDate.DoesNotExist):
				messages.error(request, "Invalid blackout date.")
			return redirect("admin_scheduling")

		elif action == "export":
			format_type = request.POST.get("format", "").strip().lower()
			if format_type == "excel":
				response = HttpResponse(content_type="application/vnd.ms-excel")
				response["Content-Disposition"] = 'attachment; filename="scheduling_export.xls"'
				writer = csv.writer(response, delimiter="\t")
				writer.writerow(["Date", "Time", "Activity Type", "Status"])
				for slot in AvailableSlot.objects.filter(
					date__gte=today,
					date__year=year,
					date__month=month,
				).order_by("date", "time"):
					writer.writerow([slot.date, slot.time or "", slot.activity_type, "Available" if slot.is_available else "Booked"])
				return response

			if format_type == "pdf":
				response = HttpResponse(content_type="application/pdf")
				response["Content-Disposition"] = 'attachment; filename="scheduling_export.pdf"'
				pdf = canvas.Canvas(response, pagesize=A4)
				width, height = A4
				y = height - 40
				pdf.setFont("Helvetica-Bold", 14)
				pdf.drawString(40, y, "Church Scheduling Report")
				y -= 22
				pdf.setFont("Helvetica", 10)
				pdf.drawString(40, y, f"Report Range: {year}-{month:02d}")
				y -= 14
				pdf.drawString(40, y, f"Generated On: {timezone.localdate().isoformat()}")
				y -= 24

				pdf.setFont("Helvetica-Bold", 10)
				pdf.drawString(40, y, "Date")
				pdf.drawString(100, y, "Time")
				pdf.drawString(160, y, "Activity Type")
				pdf.drawString(300, y, "Status")
				y -= 14
				pdf.line(40, y, width - 40, y)
				y -= 14

				pdf.setFont("Helvetica", 9)
				slots = AvailableSlot.objects.filter(
					date__gte=today,
					date__year=year,
					date__month=month,
				).order_by("date", "time")
				if not slots.exists():
					pdf.drawString(40, y, "No slots found for the selected month.")
				for slot in slots:
					pdf.drawString(40, y, slot.date.strftime("%d %B %Y"))
					pdf.drawString(100, y, slot.time.strftime("%H:%M") if slot.time else "")
					pdf.drawString(160, y, slot.activity_type)
					pdf.drawString(300, y, "Available" if slot.is_available else "Booked")
					y -= 11
					if y < 50:
						pdf.showPage()
						y = height - 40
						pdf.setFont("Helvetica-Bold", 10)
						pdf.drawString(40, y, "Date")
						pdf.drawString(100, y, "Time")
						pdf.drawString(160, y, "Activity Type")
						pdf.drawString(300, y, "Status")
						y -= 14
						pdf.line(40, y, width - 40, y)
						y -= 14
						pdf.setFont("Helvetica", 9)

				pdf.save()
				return response

			messages.error(request, "Invalid export format.")
			return redirect("admin_scheduling")

		messages.error(request, "Invalid action.")
		return redirect("admin_scheduling")

	# GET: Build calendar data
	# Build month rows for calendar display
	import calendar as cal_mod
	cal = cal_mod.Calendar(firstweekday=0)  # Monday first
	month_rows = []
	for week in cal.monthdayscalendar(year, month):
		month_rows.append(week)

	events = []
	for item in Baptism.objects.filter(baptism_date__year=year, baptism_date__month=month):
		events.append({"day": item.baptism_date.day, "label": f"Baptism: {item.person}", "color": "#0d6efd", "type": "baptism"})
	for item in BabyDedication.objects.filter(dedication_date__year=year, dedication_date__month=month):
		events.append({"day": item.dedication_date.day, "label": f"Dedication: {item.child}", "color": "#fd7e14", "type": "dedication"})
	for item in Wedding.objects.filter(wedding_date__year=year, wedding_date__month=month):
		events.append({"day": item.wedding_date.day, "label": f"Wedding: {item.groom} & {item.bride}", "color": "#6f42c1", "type": "wedding"})

	# Blackout dates for the month
	blackout_dates = BlackoutDate.objects.filter(date__year=year, date__month=month)
	for bd in blackout_dates:
		events.append({"day": bd.date.day, "label": f"BLACKOUT: {bd.reason or bd.activity_type}", "color": "#dc3545", "type": "blackout"})

	# Available slots for the month
	available_slots = AvailableSlot.objects.filter(
		date__gte=today,
		date__year=year,
		date__month=month,
	).order_by("date", "time")
	upcoming_slots = AvailableSlot.objects.filter(date__gte=today, is_available=True).order_by("date", "time")[:20]
	upcoming_blackouts = BlackoutDate.objects.filter(date__gte=today).order_by("date")[:20]
	service_configs = {
		activity_type: _service_request_config(activity_type)
		for activity_type, _label in AvailableSlot.ACTIVITY_CHOICES
	}

	return render(
		request,
		"admin/scheduling.html",
		{
			"year": year,
			"month": month,
			"today": today,
			"days": list(range(1, total_days + 1)),
			"events": events,
			"month_name": calendar.month_name[month],
			"available_slots": available_slots,
			"upcoming_slots": upcoming_slots,
			"upcoming_blackouts": upcoming_blackouts,
			"activity_choices": AvailableSlot.ACTIVITY_CHOICES,
			"blackout_activity_choices": BlackoutDate.ACTIVITY_CHOICES,
			"month_rows": month_rows,
			"service_configs": service_configs,
		},
	)


@login_required
@staff_required
def admin_reports(request):
	current_year = timezone.now().year
	months = [f"{index:02d}" for index in range(1, 13)]

	def _to_int(value, fallback):
		try:
			return int(value)
		except (TypeError, ValueError):
			return fallback

	min_baptism_year = Baptism.objects.order_by("request_date").values_list("request_date", flat=True).first()
	min_dedication_year = BabyDedication.objects.order_by("request_date").values_list("request_date", flat=True).first()
	min_wedding_year = Wedding.objects.order_by("wedding_date").values_list("wedding_date", flat=True).first()

	year_candidates = [
		value.year
		for value in [min_baptism_year, min_dedication_year, min_wedding_year]
		if value is not None
	]
	minimum_year = min(year_candidates) if year_candidates else current_year - 4
	available_years = list(range(minimum_year, current_year + 1))

	selected_start_year = _to_int(request.GET.get("start_year", current_year - 4), current_year - 4)
	selected_end_year = _to_int(request.GET.get("end_year", current_year), current_year)

	if selected_start_year not in available_years:
		selected_start_year = max(minimum_year, current_year - 4)
	if selected_end_year not in available_years:
		selected_end_year = current_year
	if selected_start_year > selected_end_year:
		selected_start_year, selected_end_year = selected_end_year, selected_start_year

	years = [year for year in available_years if selected_start_year <= year <= selected_end_year]

	def by_month(model, field):
		output = []
		for month in months:
			output.append(model.objects.filter(**{f"{field}__year": current_year, f"{field}__month": int(month)}).count())
		return output

	baptisms_monthly = by_month(Baptism, "request_date")
	dedications_monthly = by_month(BabyDedication, "request_date")
	weddings_monthly = by_month(Wedding, "wedding_date")
	certificates_monthly = by_month(Certificate, "issued_date")
	membership_growth = by_month(Person, "date_joined")

	services_per_year_baptism = [Baptism.objects.filter(request_date__year=year).count() for year in years]
	services_per_year_dedication = [BabyDedication.objects.filter(request_date__year=year).count() for year in years]
	services_per_year_wedding = [Wedding.objects.filter(wedding_date__year=year).count() for year in years]

	approved_count = Baptism.objects.filter(status=SacramentStatus.APPROVED).count() + BabyDedication.objects.filter(
		status=SacramentStatus.APPROVED
	).count()
	rejected_count = Baptism.objects.filter(status=SacramentStatus.REJECTED).count() + BabyDedication.objects.filter(
		status=SacramentStatus.REJECTED
	).count()

	return render(
		request,
		"admin/reports.html",
		{
			"month_labels": months,
			"year_labels": years,
			"available_years": available_years,
			"selected_start_year": selected_start_year,
			"selected_end_year": selected_end_year,
			"baptisms_monthly": baptisms_monthly,
			"dedications_monthly": dedications_monthly,
			"weddings_monthly": weddings_monthly,
			"services_per_year_baptism": services_per_year_baptism,
			"services_per_year_dedication": services_per_year_dedication,
			"services_per_year_wedding": services_per_year_wedding,
			"certificates_monthly": certificates_monthly,
			"membership_growth": membership_growth,
			"approval_rejection": [approved_count, rejected_count],
		},
	)


@login_required
@staff_required
def admin_report_download(request):
	def _parse_date_safe(value):
		if not value:
			return None
		try:
			return datetime.strptime(value, "%Y-%m-%d").date()
		except (ValueError, TypeError):
			return None

	from_date = _parse_date_safe(request.GET.get("from_date"))
	to_date = _parse_date_safe(request.GET.get("to_date"))
	selected_status = request.GET.get("status", "").strip()
	format_type = request.GET.get("format", "").strip().lower()
	selected_types = request.GET.getlist("types")

	if not from_date or not to_date:
		return render(
			request,
			"admin/report_download.html",
			{
				"baptism_count": Baptism.objects.count(),
				"dedication_count": BabyDedication.objects.count(),
				"wedding_count": Wedding.objects.count(),
				"earliest_date": _get_earliest_date(),
				"latest_date": _get_latest_date(),
				"from_date": request.GET.get("from_date", ""),
				"to_date": request.GET.get("to_date", ""),
				"selected_status": selected_status,
			},
		)

	if from_date > to_date:
		from_date, to_date = to_date, from_date

	if not selected_types:
		selected_types = ["baptisms", "dedications", "weddings"]

	rows = []
	if "baptisms" in selected_types:
		for b in Baptism.objects.select_related("person").filter(
			Q(baptism_date__gte=from_date, baptism_date__lte=to_date)
			| Q(baptism_date__isnull=True, request_date__gte=from_date, request_date__lte=to_date)
		).order_by("request_date"):
			if selected_status and b.status != selected_status:
				continue
			rows.append((
				"Baptism",
				str(b.person),
				str(b.baptism_date or b.request_date),
				b.status,
				b.officiant or "-",
				str(b.request_date),
			))

	if "dedications" in selected_types:
		for d in BabyDedication.objects.select_related("child", "father", "mother").filter(
			Q(dedication_date__gte=from_date, dedication_date__lte=to_date)
			| Q(dedication_date__isnull=True, request_date__gte=from_date, request_date__lte=to_date)
		).order_by("request_date"):
			if selected_status and d.status != selected_status:
				continue
			rows.append((
				"Dedication",
				str(d.child),
				str(d.dedication_date or d.request_date),
				d.status,
				f"Father: {d.father or '-'}, Mother: {d.mother or '-'}",
				d.scripture_reference or "-",
			))

	if "weddings" in selected_types:
		for w in Wedding.objects.select_related("groom", "bride").filter(
			wedding_date__gte=from_date,
			wedding_date__lte=to_date,
		).order_by("wedding_date"):
			if selected_status and w.status != selected_status:
				continue
			rows.append((
				"Wedding",
				f"{w.groom} & {w.bride}",
				str(w.wedding_date),
				w.status,
				w.officiant or "-",
				w.admin_comment or "-",
			))

	if format_type == "csv":
		response = HttpResponse(content_type="text/csv")
		response["Content-Disposition"] = f'attachment; filename="church_records_{from_date}_to_{to_date}.csv"'
		writer = csv.writer(response)
		writer.writerow([f"Church Records: {from_date} to {to_date}"])
		writer.writerow(["Generated On", timezone.localdate().isoformat()])
		writer.writerow([])
		writer.writerow(["Type", "Name", "Date", "Status", "Additional Info", "Notes"])
		for row in rows:
			writer.writerow(row)
		return response

	if format_type == "pdf":
		response = HttpResponse(content_type="application/pdf")
		response["Content-Disposition"] = f'attachment; filename="church_records_{from_date}_to_{to_date}.pdf"'
		pdf = canvas.Canvas(response, pagesize=A4)
		width, height = A4
		y = height - 40
		pdf.setFont("Helvetica-Bold", 14)
		pdf.drawString(40, y, "Church Records Report")
		y -= 22
		pdf.setFont("Helvetica", 10)
		pdf.drawString(40, y, f"Date Range: {from_date} to {to_date}")
		y -= 14
		pdf.drawString(40, y, f"Generated On: {timezone.localdate().isoformat()}")
		y -= 24
		pdf.setFont("Helvetica-Bold", 10)
		pdf.drawString(40, y, "Type")
		pdf.drawString(130, y, "Name")
		pdf.drawString(350, y, "Date")
		pdf.drawString(430, y, "Status")
		y -= 14
		pdf.line(40, y, width - 40, y)
		y -= 14
		pdf.setFont("Helvetica", 9)
		if not rows:
			pdf.drawString(40, y, "No records found for selected range.")
		for record_type, name, service_date, status, _additional, _notes in rows:
			if y < 50:
				pdf.showPage()
				y = height - 40
				pdf.setFont("Helvetica-Bold", 10)
				pdf.drawString(40, y, "Type")
				pdf.drawString(130, y, "Name")
				pdf.drawString(350, y, "Date")
				pdf.drawString(430, y, "Status")
				y -= 14
				pdf.line(40, y, width - 40, y)
				y -= 14
				pdf.setFont("Helvetica", 9)
			trimmed_name = name if len(name) <= 40 else f"{name[:37]}..."
			pdf.drawString(40, y, record_type)
			pdf.drawString(130, y, trimmed_name)
			pdf.drawString(350, y, service_date)
			pdf.drawString(430, y, status)
			y -= 13
		pdf.save()
		return response

	messages.error(request, "Select CSV or PDF format.")
	return redirect("admin_report_download")


def _get_earliest_date():
	dates = []
	baptism = Baptism.objects.exclude(baptism_date=None).order_by("baptism_date").values_list("baptism_date", flat=True).first()
	if baptism:
		dates.append(baptism)
	baptism_request = Baptism.objects.order_by("request_date").values_list("request_date", flat=True).first()
	if baptism_request:
		dates.append(baptism_request)
	dedication = BabyDedication.objects.exclude(dedication_date=None).order_by("dedication_date").values_list("dedication_date", flat=True).first()
	if dedication:
		dates.append(dedication)
	dedication_request = BabyDedication.objects.order_by("request_date").values_list("request_date", flat=True).first()
	if dedication_request:
		dates.append(dedication_request)
	wedding = Wedding.objects.exclude(wedding_date=None).order_by("wedding_date").values_list("wedding_date", flat=True).first()
	if wedding:
		dates.append(wedding)
	return min(dates) if dates else None


def _get_latest_date():
	dates = []
	baptism = Baptism.objects.exclude(baptism_date=None).order_by("-baptism_date").values_list("baptism_date", flat=True).first()
	if baptism:
		dates.append(baptism)
	baptism_request = Baptism.objects.order_by("-request_date").values_list("request_date", flat=True).first()
	if baptism_request:
		dates.append(baptism_request)
	dedication = BabyDedication.objects.exclude(dedication_date=None).order_by("-dedication_date").values_list("dedication_date", flat=True).first()
	if dedication:
		dates.append(dedication)
	dedication_request = BabyDedication.objects.order_by("-request_date").values_list("request_date", flat=True).first()
	if dedication_request:
		dates.append(dedication_request)
	wedding = Wedding.objects.exclude(wedding_date=None).order_by("-wedding_date").values_list("wedding_date", flat=True).first()
	if wedding:
		dates.append(wedding)
	return max(dates) if dates else None


@login_required
@member_required
def member_profile(request):
	member_account = request.user.member_account
	person = member_account.person
	if request.method == "POST":
		action = request.POST.get("action", "account")
		if action == "password":
			current_password = request.POST.get("current_password", "")
			new_password = request.POST.get("new_password", "")
			confirm_password = request.POST.get("confirm_password", "")

			if not new_password or not confirm_password:
				messages.error(request, "New password and confirmation are required.")
				return redirect("member_profile")
			if not request.user.check_password(current_password):
				messages.error(request, "Current password is incorrect.")
				return redirect("member_profile")
			problems = security.password_problems(new_password, request.user)
			if problems:
				messages.error(request, " ".join(problems))
				return redirect("member_profile")
			if new_password != confirm_password:
				messages.error(request, "New password and confirmation do not match.")
				return redirect("member_profile")
			if request.user.check_password(new_password):
				messages.error(request, "New password must be different from current password.")
				return redirect("member_profile")

			request.user.set_password(new_password)
			request.user.save(update_fields=["password"])
			update_session_auth_hash(request, request.user)
			messages.success(request, "Password updated successfully.")
			return redirect("member_profile")

		if action == "account":
			username = request.POST.get("username", "").strip()
			email = request.POST.get("email", "").strip()
			if not username:
				messages.error(request, "Username is required.")
				return redirect("member_profile")
			identity_error = _login_identity_error(username, email, exclude_user=request.user,
												   email_required=_is_pastor_login(request.user))
			if identity_error:
				messages.error(request, identity_error)
				return redirect("member_profile")

			request.user.username = username
			request.user.email = email
			request.user.save(update_fields=["username", "email"])
			person.email = email
			person.save(update_fields=["email", "updated_at"])
			messages.success(request, "Account details updated.")
			return redirect("member_profile")

		if action == "personal":
			first_name = request.POST.get("first_name", "").strip()
			last_name = request.POST.get("last_name", "").strip()
			gender = request.POST.get("gender", "").strip()
			dob_value, dob_error = _parse_date(request.POST.get("date_of_birth", "").strip(), "Date of birth")
			if not first_name or not last_name or not gender or dob_error:
				messages.error(request, dob_error or "First name, last name, gender and date of birth are required.")
				return redirect("member_profile")
			if dob_value and dob_value > timezone.localdate():
				messages.error(request, "Date of birth cannot be in the future.")
				return redirect("member_profile")

			person.first_name = first_name
			person.last_name = last_name
			person.gender = gender
			person.date_of_birth = dob_value
			person.save(update_fields=["first_name", "last_name", "gender", "date_of_birth", "updated_at"])

			request.user.first_name = first_name
			request.user.last_name = last_name
			request.user.save(update_fields=["first_name", "last_name"])
			messages.success(request, "Personal profile updated.")
			return redirect("member_profile")

		if action == "contact":
			phone = request.POST.get("phone", "").strip()
			email = request.POST.get("email", "").strip()
			address = request.POST.get("address", "").strip()
			remove_photo = request.POST.get("remove_photo") == "on"
			uploaded_photo = request.FILES.get("profile_photo")
			email_error = _login_identity_error(None, email, exclude_user=request.user,
												email_required=_is_pastor_login(request.user))
			phone_error = _validate_phone(phone) or _contact_taken(phone=phone, user=request.user)
			if email_error or phone_error:
				messages.error(request, email_error or phone_error)
				return redirect("member_profile")

			if uploaded_photo:
				if not getattr(uploaded_photo, "content_type", "").startswith("image/"):
					messages.error(request, "Profile picture must be an image file.")
					return redirect("member_profile")
				if uploaded_photo.size > 5 * 1024 * 1024:
					messages.error(request, "Profile picture must be 5MB or smaller.")
					return redirect("member_profile")

			person.phone = phone
			person.email = email
			person.address = address
			person.save(update_fields=["phone", "email", "address", "updated_at"])

			request.user.email = email
			request.user.save(update_fields=["email"])

			if remove_photo and member_account.profile_photo:
				member_account.profile_photo.delete(save=False)
				member_account.profile_photo = ""
			if uploaded_photo:
				if member_account.profile_photo:
					member_account.profile_photo.delete(save=False)
				member_account.profile_photo = uploaded_photo
			member_account.save()

			messages.success(request, "Contact information updated.")
			return redirect("member_profile")

		messages.error(request, "Invalid action.")
		return redirect("member_profile")
	return render(
		request,
		"member/profile.html",
		{
			"person": person,
			"member_account": member_account,
			"gender_choices": Person.GENDER_CHOICES,
		},
	)


@login_required
@member_required
def member_baptism_request(request):
	"""Members ask to be baptised; the church sets the date when it schedules them."""
	person = request.user.member_account.person
	existing = Baptism.objects.filter(person=person).first()
	config = _service_request_config(AvailableSlot.ACTIVITY_BAPTISM)
	age_error = _baptism_age_error(person, timezone.localdate(), "today")

	if request.method == "POST":
		if not config.is_open:
			messages.error(request, "Baptism requests are currently not open.")
			return redirect("member_dashboard")
		if age_error:
			messages.error(request, age_error)
			return redirect("member_baptism_request")
		if existing and existing.status not in BAPTISM_RESUBMITTABLE_STATUSES:
			messages.error(request, "You already have a baptism request/record. You can request again only if it was cancelled or not approved.")
			return redirect("member_dashboard")

		previous_status = existing.status if existing else ""
		if existing:
			existing.status = SacramentStatus.PENDING
			existing.available_slot = None
			existing.baptism_date = None
			existing.admin_comment = ""
			existing.save(update_fields=["status", "available_slot", "baptism_date", "admin_comment", "updated_at"])
			baptism_obj = existing
			messages.success(request, "Baptism request resubmitted.")
		else:
			baptism_obj = Baptism.objects.create(
				person=person,
				request_date=timezone.localdate(),
				status=SacramentStatus.PENDING,
			)
			messages.success(request, "Baptism request submitted.")
		BaptismStatusHistory.record(baptism_obj, request.user, "resubmit" if existing else "submit", previous_status)
		review_url = request.build_absolute_uri(
			reverse("admin_baptism_review", kwargs={"baptism_id": baptism_obj.id})
		)
		notifications.notify_admin_new_baptism(baptism_obj, review_url)
		log(request.user, "create", ActivityLog.CAT_BAPTISM, f"{person.first_name} {person.last_name} submitted a baptism request.")
		return redirect("member_dashboard")

	return render(request, "member/baptism_request.html", {
		"existing": existing,
		"service_config": config,
		"can_submit": existing is None or existing.status in BAPTISM_RESUBMITTABLE_STATUSES,
		"age_error": age_error,
		"minimum_age": Baptism.MINIMUM_AGE,
	})


@login_required
@member_required
def member_baptism_delete(request):
	if request.method != "POST":
		raise Http404
	person = request.user.member_account.person
	baptism = get_object_or_404(Baptism, person=person)
	if baptism.status not in MEMBER_DELETABLE_REQUEST_STATUSES:
		messages.error(request, "Only pending or rejected baptism requests can be deleted.")
		return redirect("member_baptism_status")
	if _delete_member_request(request, "baptism", baptism):
		messages.success(request, "Your baptism request has been deleted.")
	return redirect("member_dashboard")


@login_required
@member_required
def member_wedding_request(request):
	"""
	Submit a wedding request. A non-member partner is stored as a Person (reused if already known)
	and their details are kept as JSON on the request.
	"""
	member_person = request.user.member_account.person
	config = _service_request_config(AvailableSlot.ACTIVITY_WEDDING)
	member_choices = Person.objects.filter(is_member=True, is_active=True).exclude(id=member_person.id).order_by("last_name", "first_name")
	available_slots = _wedding_slots()
	active_request_exists = WeddingRequest.objects.filter(
		Q(submitter=member_person) | Q(partner=member_person),
		status__in=[SacramentStatus.PENDING, SacramentStatus.APPROVED],
	).exists()
	context = {
		"member_choices": member_choices,
		"available_slots": available_slots,
		"active_request_exists": active_request_exists,
		"service_config": config,
	}

	def fail(message):
		messages.error(request, message)
		return render(request, "member/wedding_request.html", context)

	if request.method == "POST":
		if not config.is_open:
			messages.error(request, "Wedding requests are currently not open.")
			return redirect("member_dashboard")
		if active_request_exists:
			messages.error(request, "You already have an active wedding request.")
			return redirect("member_dashboard")
		owner_role = request.POST.get("owner_role", "").strip().lower()
		if request.POST.get("has_read") != "on":
			return fail("Please read and acknowledge the process before submitting.")
		if owner_role not in {"groom", "bride"}:
			return fail("Select whether you are the groom or the bride.")

		# --- Slot (validated before anything is saved) ---
		requested_slot = None
		slot_id = request.POST.get("available_slot", "").strip()
		if available_slots.exists() and not slot_id:
			return fail("Please select an available wedding date and time.")
		if slot_id:
			requested_slot = _resolve_wedding_slot(slot_id)
			if requested_slot is None:
				return fail("Invalid or past wedding slot selected.")

		# --- Uploads ---
		couple_photo = request.FILES.get("couple_photo")
		submitter_health_document = request.FILES.get("submitter_health_document")
		upload_error = (
			(couple_photo and _validate_wedding_photo(couple_photo))
			or (submitter_health_document and _validate_health_document(submitter_health_document, "Your"))
		)
		if upload_error:
			return fail(upload_error)

		# --- Partner ---
		partner_member_id = request.POST.get("partner_member_id", "").strip()
		partner_is_member = bool(partner_member_id)
		partner_non_member_data = {}
		new_partner_fields = None
		if partner_is_member:
			try:
				partner = Person.objects.get(id=partner_member_id, is_member=True, is_active=True)
			except (ValueError, ValidationError, Person.DoesNotExist):
				return fail("Select a valid church member partner or provide non-member details.")
			if partner.id == member_person.id:
				return fail("You cannot submit a wedding request with yourself as both groom and bride.")
		else:
			fields = {
				key: request.POST.get(f"partner_{key}", "").strip()
				for key in ("first_name", "last_name", "gender", "phone", "email", "address", "church_name",
							"province", "district", "sector", "cell", "village")
			}
			partner_dob, partner_dob_error = _parse_date(request.POST.get("partner_date_of_birth", ""), "Partner date of birth")
			required = ("first_name", "last_name", "gender", "church_name", "province", "district", "sector", "cell", "village")
			fields["gender"] = "Female" if owner_role == "groom" else "Male"  # the partner of a groom is the bride
			if partner_dob_error or any(not fields[key] for key in required):
				return fail(
					partner_dob_error
					or "Complete non-member partner details, including church and full location (province, district, sector, cell, village)."
				)
			if partner_dob > timezone.localdate():
				return fail("Partner date of birth cannot be in the future.")
			contact_error = _validate_email_value(fields["email"]) or _validate_phone(fields["phone"])
			if contact_error:
				return fail(contact_error)
			fields["phone"] = normalize_phone(fields["phone"])
			partner_non_member_data = dict(fields, date_of_birth=partner_dob.isoformat())
			# Reuse the non-member if they are already on record (e.g. from an earlier request).
			partner = Person.objects.filter(
				first_name__iexact=fields["first_name"], last_name__iexact=fields["last_name"],
				date_of_birth=partner_dob, is_member=False,
			).first()
			taken = _contact_taken(phone=fields["phone"], email=fields["email"], person=partner,
								   label="Your partner's")
			if taken:
				return fail(taken)
			if partner is None:
				new_partner_fields = {key: fields[key] for key in fields if key != "church_name"}
				new_partner_fields["date_of_birth"] = partner_dob
				partner = Person(**new_partner_fields)

		# --- Eligibility: gender, age on the wedding date, existing marriages ---
		groom, bride = (member_person, partner) if owner_role == "groom" else (partner, member_person)
		errors = _wedding_eligibility_errors(groom, bride, on_date=requested_slot.date if requested_slot else None)
		if errors:
			for error in errors[:-1]:
				messages.error(request, error)
			return fail(errors[-1])

		with transaction.atomic():
			if new_partner_fields is not None:
				partner = Person.objects.create(**new_partner_fields, is_member=False, is_visitor=False, is_child_profile=False)
			wrequest = WeddingRequest.objects.create(
				submitter=member_person,
				partner=partner,
				partner_is_member=partner_is_member,
				partner_non_member_data=partner_non_member_data,
				partner_gender_expected="Female" if owner_role == "groom" else "Male",
				available_slot=requested_slot,
				submitter_role=owner_role,
				couple_photo=couple_photo,
				submitter_health_document=submitter_health_document,
				status=SacramentStatus.PENDING,
			)
		review_url = request.build_absolute_uri(
			reverse("admin_wedding_request_review", kwargs={"request_id": wrequest.id})
		)
		notifications.notify_admin_new_wedding_request(wrequest, review_url)
		log(request.user, "create", ActivityLog.CAT_WEDDING, f"{member_person.first_name} {member_person.last_name} submitted a wedding request.")
		messages.success(request, "Wedding request submitted.")
		return redirect("member_dashboard")

	return render(request, "member/wedding_request.html", context)


@login_required
@member_required
def member_wedding_status(request, request_id):
	"""Show the status of a wedding request."""
	wrequest = get_object_or_404(WeddingRequest, id=request_id)
	member_person = request.user.member_account.person

	if wrequest.submitter != member_person and wrequest.partner != member_person:
		raise Http404

	is_submitter = wrequest.submitter == member_person

	linked_wedding = Wedding.objects.filter(wedding_request=wrequest).first()
	wedding_cert = None
	if linked_wedding and linked_wedding.status == SacramentStatus.MARRIED:
		wedding_cert = (
			Certificate.objects.filter(
				service_type=Certificate.WEDDING,
				object_id=linked_wedding.id,
				is_valid=True,
			).exclude(certificate_file="").order_by("-issued_date").first()
		)

	return render(request, "member/wedding_status.html", {
		"wrequest": wrequest,
		"can_edit": is_submitter and wrequest.status == SacramentStatus.PENDING,
		"can_cancel": is_submitter and wrequest.status == SacramentStatus.PENDING,
		"can_delete": is_submitter and wrequest.status in MEMBER_DELETABLE_REQUEST_STATUSES,
		"can_resubmit": is_submitter and wrequest.status in [SacramentStatus.REJECTED, SacramentStatus.CANCELLED],
		"show_application_form": wrequest.status == SacramentStatus.APPROVED,
		"linked_wedding": linked_wedding,
		"wedding_cert": wedding_cert,
		"counselling_sessions": (
			linked_wedding.counselling_sessions.exclude(status=CounsellingSession.CANCELLED).only(
				"date", "time", "location", "topic", "status", "wedding_id",
			) if linked_wedding else []
		),
	})


@login_required
@member_required
def member_wedding_delete(request, request_id):
	if request.method != "POST":
		raise Http404
	wrequest = get_object_or_404(WeddingRequest, id=request_id)
	if wrequest.submitter != request.user.member_account.person:
		raise Http404
	if wrequest.status not in MEMBER_DELETABLE_REQUEST_STATUSES:
		messages.error(request, "Only pending or rejected wedding requests can be deleted.")
		return redirect("member_wedding_status", request_id=request_id)
	if _delete_member_request(request, "wedding-request", wrequest):
		messages.success(request, "Your wedding request has been deleted.")
	return redirect("member_dashboard")


@login_required
@member_required
def member_wedding_cancel(request, request_id):
	"""Member cancels their own pending wedding request."""
	if request.method != "POST":
		return redirect("member_wedding_status", request_id=request_id)

	wrequest = get_object_or_404(WeddingRequest, id=request_id)
	member_person = request.user.member_account.person
	if wrequest.submitter != member_person:
		raise Http404

	if wrequest.status != SacramentStatus.PENDING:
		messages.error(request, "This request cannot be removed in its current status.")
		return redirect("member_wedding_status", request_id=request_id)

	notifications.notify_admin_wedding_cancelled(wrequest)
	log(request.user, "cancel", ActivityLog.CAT_WEDDING,
		f"{wrequest.submitter.first_name} {wrequest.submitter.last_name} withdrew their wedding request.")
	# A pending request never held its slot, so there is nothing to release.
	WeddingRequest.objects.filter(id=wrequest.id).update(
		status=SacramentStatus.CANCELLED, available_slot=None, updated_at=timezone.now(),
	)
	messages.success(request, "Your wedding request has been cancelled.")
	return redirect("member_dashboard")


@login_required
@member_required
def member_wedding_edit(request, request_id):
	"""Member edits their pending wedding request (slot, photo, health docs)."""
	wrequest = get_object_or_404(WeddingRequest, id=request_id)
	member_person = request.user.member_account.person
	if wrequest.submitter != member_person:
		raise Http404

	if wrequest.status != SacramentStatus.PENDING:
		messages.error(request, "You can only edit a request while it is pending.")
		return redirect("member_wedding_status", request_id=request_id)

	available_slots = _wedding_slots()

	member_choices = Person.objects.filter(is_member=True, is_active=True).exclude(id=member_person.id).order_by("last_name", "first_name")

	if request.method == "POST":
		upload_error = (
			("couple_photo" in request.FILES and _validate_wedding_photo(request.FILES["couple_photo"]))
			or ("submitter_health_document" in request.FILES and _validate_health_document(request.FILES["submitter_health_document"], "Your"))
			or ("partner_health_document" in request.FILES and _validate_health_document(request.FILES["partner_health_document"], "Partner"))
		)
		if upload_error:
			messages.error(request, upload_error)
			return redirect("member_wedding_edit", request_id=request_id)
		slot_id = request.POST.get("available_slot") or None
		slot = None
		if available_slots.exists() and not slot_id:
			messages.error(request, "Please select an available wedding date and time.")
			return redirect("member_wedding_edit", request_id=request_id)
		if slot_id:
			slot = AvailableSlot.objects.filter(
				id=slot_id,
				activity_type=AvailableSlot.ACTIVITY_WEDDING,
				is_available=True,
				date__gte=timezone.localdate(),
			).first()
			if not slot:
				messages.error(request, "Invalid or past wedding slot selected.")
				return redirect("member_wedding_edit", request_id=request_id)

		qs_update = {"updated_at": timezone.now(), "available_slot": slot}

		# --- Partner editing ---
		if not wrequest.partner_is_member:
			# Non-member partner: update JSON data + the linked Person record
			p_first = request.POST.get("partner_first_name", "").strip()
			p_last = request.POST.get("partner_last_name", "").strip()
			p_gender = "Female" if wrequest.submitter_role == "groom" else "Male"  # fixed by the partner's role
			p_dob_raw = request.POST.get("partner_date_of_birth", "").strip()
			p_phone = request.POST.get("partner_phone", "").strip()
			p_email = request.POST.get("partner_email", "").strip()
			p_address = request.POST.get("partner_address", "").strip()
			p_church = request.POST.get("partner_church_name", "").strip()
			p_province = request.POST.get("partner_province", "").strip()
			p_district = request.POST.get("partner_district", "").strip()
			p_sector = request.POST.get("partner_sector", "").strip()
			p_cell = request.POST.get("partner_cell", "").strip()
			p_village = request.POST.get("partner_village", "").strip()

			p_dob, p_dob_error = _parse_date(p_dob_raw, "Partner date of birth")
			email_err = (_validate_email_value(p_email) or _contact_taken(email=p_email, person=wrequest.partner,
																		label="Your partner's")) if p_email else None
			phone_err = (_validate_phone(p_phone) or _contact_taken(phone=p_phone, person=wrequest.partner,
																	label="Your partner's")) if p_phone else None

			if p_dob_error or email_err or phone_err:
				messages.error(request, p_dob_error or email_err or phone_err)
				return render(request, "member/wedding_edit.html", {
					"wrequest": wrequest,
					"available_slots": available_slots,
					"member_choices": member_choices,
				})

			if p_first and p_last:
				new_json = dict(wrequest.partner_non_member_data)
				new_json.update({
					"first_name": p_first,
					"last_name": p_last,
					"gender": p_gender,
					"date_of_birth": p_dob.isoformat() if p_dob else new_json.get("date_of_birth", ""),
					"phone": normalize_phone(p_phone),
					"email": p_email,
					"address": p_address,
					"church_name": p_church,
					"province": p_province,
					"district": p_district,
					"sector": p_sector,
					"cell": p_cell,
					"village": p_village,
				})
				qs_update["partner_non_member_data"] = new_json
				# Also update the Person record that was created for the non-member partner
				if wrequest.partner_id:
					Person.objects.filter(id=wrequest.partner_id).update(
						first_name=p_first,
						last_name=p_last,
						gender=p_gender,
						date_of_birth=p_dob if p_dob else wrequest.partner.date_of_birth,
						phone=normalize_phone(p_phone),
						email=p_email,
						address=p_address,
						province=p_province,
						district=p_district,
						sector=p_sector,
						cell=p_cell,
						village=p_village,
					)
		else:
			new_partner_id = request.POST.get("partner_member_id", "").strip()
			if new_partner_id and new_partner_id != str(wrequest.partner_id):
				try:
					new_partner = Person.objects.get(id=new_partner_id, is_member=True, is_active=True)
				except (ValueError, ValidationError, Person.DoesNotExist):
					messages.error(request, "Select a valid church member partner.")
					return redirect("member_wedding_edit", request_id=request_id)
				if new_partner.id != member_person.id:
					if wrequest.submitter_role == "groom":
						groom, bride = member_person, new_partner
					else:
						groom, bride = new_partner, member_person
					errors = _wedding_eligibility_errors(groom, bride, on_date=slot.date if slot else None, exclude_request=wrequest)
					if errors:
						for error in errors:
							messages.error(request, error)
						return redirect("member_wedding_edit", request_id=request_id)
					qs_update["partner"] = new_partner

		WeddingRequest.objects.filter(id=wrequest.id).update(**qs_update)

		wrequest.refresh_from_db()
		from django.db.models import Model as _Model
		if "couple_photo" in request.FILES:
			wrequest.couple_photo = request.FILES["couple_photo"]
			_Model.save(wrequest, update_fields=["couple_photo"])
		if "submitter_health_document" in request.FILES:
			wrequest.submitter_health_document = request.FILES["submitter_health_document"]
			_Model.save(wrequest, update_fields=["submitter_health_document"])
		if "partner_health_document" in request.FILES:
			wrequest.partner_health_document = request.FILES["partner_health_document"]
			_Model.save(wrequest, update_fields=["partner_health_document"])

		messages.success(request, "Your wedding request has been updated.")
		return redirect("member_wedding_status", request_id=wrequest.id)

	return render(request, "member/wedding_edit.html", {
		"wrequest": wrequest,
		"available_slots": available_slots,
		"member_choices": member_choices,
	})


@login_required
@member_required
def member_wedding_resubmit(request, request_id):
	"""Member resubmits a rejected or cancelled wedding request."""
	if request.method != "POST":
		return redirect("member_wedding_status", request_id=request_id)

	wrequest = get_object_or_404(WeddingRequest, id=request_id)
	member_person = request.user.member_account.person
	if wrequest.submitter != member_person:
		raise Http404

	if wrequest.status not in [SacramentStatus.REJECTED, SacramentStatus.CANCELLED]:
		messages.error(request, "This request cannot be resubmitted in its current status.")
		return redirect("member_wedding_status", request_id=request_id)
	if not _service_request_config(AvailableSlot.ACTIVITY_WEDDING).is_open:
		messages.error(request, "Wedding requests are currently not open.")
		return redirect("member_wedding_status", request_id=request_id)
	if WeddingRequest.objects.filter(
		Q(submitter=member_person) | Q(partner=member_person),
		status__in=[SacramentStatus.PENDING, SacramentStatus.APPROVED],
	).exclude(id=wrequest.id).exists():
		messages.error(request, "You already have another active wedding request.")
		return redirect("member_wedding_status", request_id=request_id)

	# An old slot that has passed or been taken is dropped; the admin will set a date.
	slot = wrequest.available_slot
	if slot and (slot.date < timezone.localdate() or not slot.is_available):
		slot = None
	if wrequest.partner:
		groom, bride = (wrequest.submitter, wrequest.partner) if wrequest.submitter_role == "groom" else (wrequest.partner, wrequest.submitter)
		errors = _wedding_eligibility_errors(groom, bride, on_date=slot.date if slot else None, exclude_request=wrequest)
		if errors:
			for error in errors:
				messages.error(request, error)
			return redirect("member_wedding_status", request_id=request_id)

	WeddingRequest.objects.filter(id=wrequest.id).update(
		status=SacramentStatus.PENDING,
		available_slot=slot,
		updated_at=timezone.now(),
	)
	review_url = request.build_absolute_uri(
		reverse("admin_wedding_request_review", kwargs={"request_id": wrequest.id})
	)
	notifications.notify_admin_new_wedding_request(wrequest, review_url)
	notify_member(wrequest.submitter, MemberNotification.CAT_WEDDING,
		"Your wedding request has been resubmitted and is under review.")
	log(request.user, "create", ActivityLog.CAT_WEDDING,
		f"{wrequest.submitter.first_name} {wrequest.submitter.last_name} resubmitted their wedding request.")
	messages.success(request, "Your wedding request has been resubmitted for review.")
	return redirect("member_wedding_status", request_id=wrequest.id)


@login_required
@member_required
def member_wedding_consent(request, invite_code):
	"""Redirect legacy invite links now that partner confirmation is not required."""
	messages.info(request, "Partner confirmation is no longer required for wedding requests.")
	return redirect("member_dashboard")


def _member_family_children(person):
	"""Children already linked to this member through an earlier dedication request."""
	child_ids = BabyDedication.objects.filter(Q(father=person) | Q(mother=person)).values_list("child_id", flat=True)
	return Person.objects.filter(id__in=child_ids, is_child_profile=True).order_by("first_name", "last_name")


def _dedication_form_context(member_person, form, dedication=None):
	return {
		"form": form,
		"dedication": dedication,
		"family_children": _member_family_children(member_person) if dedication is None else Person.objects.none(),
		"member_choices": Person.objects.filter(is_member=True, is_active=True, is_child_profile=False)
		.exclude(id=member_person.id).order_by("first_name", "last_name"),
		"max_child_age": BabyDedication.MAX_CHILD_AGE,
		"service_config": _service_request_config(AvailableSlot.ACTIVITY_DEDICATION),
	}


def _dedication_initial_form(dedication, member_person):
	"""Pre-fill the request form from an existing (rejected) dedication."""
	role = "father" if dedication.father_id == member_person.id else "mother"
	other = dedication.mother if role == "father" else dedication.father
	child = dedication.child
	form = {
		"my_role": role,
		"child_first_name": child.first_name,
		"child_last_name": child.last_name,
		"child_gender": child.gender,
		"child_date_of_birth": child.date_of_birth.isoformat() if child.date_of_birth else "",
		"scripture_reference": dedication.scripture_reference,
		"scripture_text": dedication.scripture_text,
		"single_parent_reason": dedication.single_parent_reason,
	}
	if other is None:
		form["other_parent_mode"] = "none"
	elif other.is_member:
		form.update(other_parent_mode="member", other_member_id=str(other.id))
	else:
		form.update(
			other_parent_mode="non_member", other_first_name=other.first_name, other_last_name=other.last_name,
			other_phone=other.phone,
		)
	return form


def _parse_member_dedication(request, member_person, dedication=None):
	"""
	Read and check the member's dedication form. Nothing is saved: people who are new to the
	church are returned unsaved. Returns (data, error).
	"""
	post = request.POST
	role = post.get("my_role", "").strip()
	if role not in {"father", "mother"}:
		return None, "Say whether you are the child's father or mother."

	# --- the child -----------------------------------------------------------
	if dedication is None and post.get("child_mode") == "existing":
		child = _pick_by_id(post.get("child_id", "").strip(), _member_family_children(member_person))
		if child is None:
			return None, "Select one of your children, or enter a new child."
	else:
		first = post.get("child_first_name", "").strip()
		last = post.get("child_last_name", "").strip()
		gender = post.get("child_gender", "").strip()
		dob, dob_error = _parse_date(post.get("child_date_of_birth", ""), "Child date of birth")
		if not first or not last or gender not in {"Male", "Female"} or dob_error:
			return None, dob_error or "Child first name, last name, gender and date of birth are required."
		if dedication is not None:
			child = dedication.child  # A resubmission corrects the same child.
		else:
			# Reuse the child's profile if the church already has it.
			child = Person.objects.filter(
				first_name__iexact=first, last_name__iexact=last, date_of_birth=dob, is_child_profile=True,
			).first() or Person(is_member=False, is_child_profile=True)
		child.first_name, child.last_name, child.gender, child.date_of_birth = first, last, gender, dob
	age_error = _child_age_error(child.date_of_birth, timezone.localdate())
	if age_error:
		return None, age_error
	conflict = _dedication_conflict(child, exclude_id=dedication.id if dedication else None)
	if conflict:
		return None, _conflict_message(conflict)

	# --- the other parent --------------------------------------------------------
	mode = post.get("other_parent_mode", "").strip()
	other, reason = None, ""
	if mode == "member":
		other = _pick_by_id(
			post.get("other_member_id", "").strip(),
			Person.objects.filter(is_member=True, is_active=True, is_child_profile=False).exclude(id=member_person.id),
		)
		if other is None:
			return None, "Select the other parent from the members list."
	elif mode == "non_member":
		first = post.get("other_first_name", "").strip()
		last = post.get("other_last_name", "").strip()
		phone = post.get("other_phone", "").strip()
		if not first or not last or not phone:
			return None, "Give the other parent's first name, last name and phone number."
		phone_error = _validate_phone(phone)
		if phone_error:
			return None, phone_error
		# The phone number tells whether the other parent is already on record (e.g. from an earlier child).
		holder = phone_holder(phone)
		if holder is None:
			other = Person(first_name=first, last_name=last, date_of_birth=None, phone=phone,
						   gender="Female" if role == "father" else "Male", is_member=False)
		elif (isinstance(holder, Person) and not holder.is_member and not holder.is_child_profile
			  and holder.first_name.lower() == first.lower() and holder.last_name.lower() == last.lower()):
			other = holder
		else:
			return None, _contact_taken(phone=phone, label="The other parent's")
	elif mode == "none":
		reason = post.get("single_parent_reason", "").strip()
	else:
		return None, "Choose who the other parent is, or say that you are a single parent."

	father, mother = (member_person, other) if role == "father" else (other, member_person)
	parent_error = _dedication_parent_errors(father, mother, reason, child=child)
	if parent_error:
		return None, parent_error

	scripture_reference = post.get("scripture_reference", "").strip()
	scripture_text = post.get("scripture_text", "").strip()
	if not scripture_reference or not scripture_text:
		return None, "Scripture reference and verse are required."

	return {
		"child": child, "father": father, "mother": mother, "single_parent_reason": reason,
		"scripture_reference": scripture_reference, "scripture_text": scripture_text,
	}, None


def _save_member_dedication(data, dedication=None, requested_by=None):
	with transaction.atomic():
		child = data["child"]
		child.is_child_profile = True
		child.save()
		for parent in (data["father"], data["mother"]):
			if parent is not None and (parent._state.adding or not parent.is_member):
				parent.save()
		if dedication is None:
			dedication = BabyDedication(request_date=timezone.localdate(), requested_by=requested_by)
		dedication.child = child
		dedication.father = data["father"]
		dedication.mother = data["mother"]
		dedication.single_parent_reason = data["single_parent_reason"]
		dedication.scripture_reference = data["scripture_reference"]
		dedication.scripture_text = data["scripture_text"]
		dedication.status = SacramentStatus.PENDING
		dedication.available_slot = None
		dedication.dedication_date = None
		dedication.admin_comment = ""
		dedication.save()
	return dedication


@login_required
@member_required
def member_dedication_request(request):
	"""Members ask for a child to be dedicated; the church sets the date when it schedules them."""
	member_person = request.user.member_account.person
	config = _service_request_config(AvailableSlot.ACTIVITY_DEDICATION)

	if request.method == "POST":
		if not config.is_open:
			messages.error(request, "Dedication requests are currently not open.")
			return redirect("member_dashboard")
		data, error = _parse_member_dedication(request, member_person)
		if error:
			messages.error(request, error)
			return render(request, "member/dedication_request.html",
						  _dedication_form_context(member_person, request.POST))
		dedication = _save_member_dedication(data, requested_by=member_person)
		DedicationStatusHistory.record(dedication, request.user, "submit", "")
		review_url = request.build_absolute_uri(reverse("admin_dedication_review", kwargs={"dedication_id": dedication.id}))
		notifications.notify_admin_new_dedication(dedication, review_url)
		other = dedication.mother if dedication.father_id == member_person.id else dedication.father
		if other is not None and other.is_member:
			notify_member(other, MemberNotification.CAT_DEDICATION,
						  f"{member_person} submitted a dedication request for {dedication.child}.")
		notifications.send_dedication_update(
			dedication, "Baby dedication request received",
			f"{member_person} submitted a baby dedication request for {dedication.child}. The church office will review "
			"it, and you will receive an email at each step: approval, the dedication date and the certificate.")
		log(request.user, "create", ActivityLog.CAT_DEDICATION, f"{member_person} submitted a dedication request for {dedication.child}.")
		messages.success(request, "Dedication request submitted. The church will set the date.")
		return redirect("member_dashboard")

	initial = {"my_role": "mother" if member_person.gender == "Female" else "father", "child_mode": "new"}
	return render(request, "member/dedication_request.html", _dedication_form_context(member_person, initial))


@login_required
@member_required
def member_dedication_edit(request, dedication_id):
	"""Correct a rejected request and send it again."""
	person = request.user.member_account.person
	dedication = get_object_or_404(
		BabyDedication.objects.select_related("child", "father", "mother"),
		id=dedication_id, status=SacramentStatus.REJECTED,
	)
	if person not in dedication.parents:
		raise Http404

	if request.method == "POST":
		data, error = _parse_member_dedication(request, person, dedication)
		if error:
			messages.error(request, error)
			return render(request, "member/dedication_request.html",
						  _dedication_form_context(person, request.POST, dedication))
		previous_status = dedication.status
		_save_member_dedication(data, dedication)
		DedicationStatusHistory.record(dedication, request.user, "resubmit", previous_status)
		notifications.send_dedication_update(
			dedication, "Baby dedication request resubmitted",
			f"{person} corrected and resubmitted the baby dedication request for {dedication.child}. "
			"The church office will review it again.")
		review_url = request.build_absolute_uri(reverse("admin_dedication_review", kwargs={"dedication_id": dedication.id}))
		notifications.notify_admin_new_dedication(dedication, review_url)
		log(request.user, "update", ActivityLog.CAT_DEDICATION, f"{person} resubmitted the dedication request for {dedication.child}.")
		messages.success(request, "Dedication request resubmitted.")
		return redirect("member_dashboard")

	return render(request, "member/dedication_request.html",
				  _dedication_form_context(person, _dedication_initial_form(dedication, person), dedication))


@login_required
@member_required
def member_dedication_cancel(request, dedication_id):
	if request.method != "POST":
		raise Http404
	person = request.user.member_account.person
	dedication = get_object_or_404(BabyDedication.objects.select_related("child", "father", "mother"), id=dedication_id)
	if person not in dedication.parents:
		raise Http404
	if dedication.status not in DEDICATION_OPEN_STATUSES:
		messages.error(request, "This request can no longer be cancelled.")
		return redirect("member_dedication_status", dedication_id=dedication.id)
	reason = request.POST.get("reason", "").strip()
	previous_status = dedication.status
	_cancel_dedication(dedication, f"Cancelled by {person}." + (f" {reason}" if reason else ""))
	DedicationStatusHistory.record(dedication, request.user, "member_cancel", previous_status, reason)
	for parent in dedication.parents:
		if parent.id != person.id:
			notify_member(parent, MemberNotification.CAT_DEDICATION, f"{person} cancelled the dedication request for {dedication.child}.")
	notifications.send_dedication_update(
		dedication, "Baby dedication request cancelled",
		f"{person} cancelled the baby dedication request for {dedication.child}." + (f" Reason: {reason}" if reason else ""),
		exclude=person)
	log(request.user, "cancel", ActivityLog.CAT_DEDICATION, f"{person} cancelled the dedication request for {dedication.child}.")
	messages.success(request, "Dedication request cancelled.")
	return redirect("member_dashboard")


@login_required
@member_required
def member_dedication_delete(request, dedication_id):
	if request.method != "POST":
		raise Http404
	person = request.user.member_account.person
	dedication = get_object_or_404(BabyDedication, id=dedication_id)
	if dedication.requested_by_id:
		if dedication.requested_by_id != person.id:
			raise Http404
	elif person not in dedication.parents:
		raise Http404
	if dedication.status not in MEMBER_DELETABLE_REQUEST_STATUSES:
		messages.error(request, "Only pending or rejected dedication requests can be deleted.")
		return redirect("member_dedication_status", dedication_id=dedication.id)
	if _delete_member_request(request, "dedication", dedication):
		messages.success(request, "Your dedication request has been deleted.")
	return redirect("member_dashboard")


def _member_certificates(person):
	baptism_ids = list(Baptism.objects.filter(person=person).values_list("id", flat=True))
	dedication_ids = list(BabyDedication.objects.filter(Q(father=person) | Q(mother=person)).values_list("id", flat=True))
	wedding_ids = list(Wedding.objects.filter(Q(groom=person) | Q(bride=person)).values_list("id", flat=True))

	return Certificate.objects.filter(
		Q(service_type=Certificate.BAPTISM, object_id__in=baptism_ids)
		| Q(service_type=Certificate.DEDICATION, object_id__in=dedication_ids)
		| Q(service_type=Certificate.WEDDING, object_id__in=wedding_ids)
	).order_by("-issued_date")


@method_decorator([login_required, member_required], name="dispatch")
class MemberCertificateListView(TemplateView):
	template_name = "member/certificate_list.html"

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		certificates = _member_certificates(self.request.user.member_account.person)
		paginator = Paginator(certificates, 10)
		context["page_obj"] = paginator.get_page(self.request.GET.get("page"))
		context["page_query"] = _query_without_page(self.request)
		return context


@login_required
@member_required
def member_notifications(request):
	MemberNotification.objects.filter(user=request.user, is_read=False).update(is_read=True)
	qs = MemberNotification.objects.filter(user=request.user)
	paginator = Paginator(qs, 20)
	return render(request, "member/notifications.html", {
		"page_obj": paginator.get_page(request.GET.get("page")),
	})


@login_required
@member_required
def member_mark_notifications_read(request):
	if request.method == "POST":
		MemberNotification.objects.filter(user=request.user, is_read=False).update(is_read=True)
	return redirect(request.POST.get("next") or "member_dashboard")


@login_required
@member_required
def member_baptism_status(request):
	person = request.user.member_account.person
	baptism = get_object_or_404(Baptism, person=person)
	latest_certificate = (
		Certificate.objects.filter(service_type=Certificate.BAPTISM, object_id=baptism.id)
		.exclude(certificate_file="")
		.order_by("-is_valid", "-issued_date", "-created_at")
		.first()
	)
	return render(request, "member/baptism_status.html", {
		"baptism": baptism,
		"latest_certificate": latest_certificate,
	})


@login_required
@member_required
def member_dedication_status(request, dedication_id):
	person = request.user.member_account.person
	dedication = get_object_or_404(BabyDedication, id=dedication_id)
	if person not in dedication.parents:
		raise Http404
	latest_certificate = (
		Certificate.objects.filter(service_type=Certificate.DEDICATION, object_id=dedication.id, is_valid=True)
		.exclude(certificate_file="")
		.order_by("-issued_date", "-created_at")
		.first()
	)
	return render(request, "member/dedication_status.html", {
		"dedication": dedication,
		"latest_certificate": latest_certificate,
		"can_cancel": dedication.status in DEDICATION_OPEN_STATUSES,
		"can_delete": (
			dedication.status in MEMBER_DELETABLE_REQUEST_STATUSES
			and (
				dedication.requested_by_id == person.id
				if dedication.requested_by_id
				else person in dedication.parents
			)
		),
	})


def verify_certificate(request, certificate_number):
	certificate = Certificate.objects.filter(certificate_number=certificate_number).first()
	if not certificate:
		return render(request, "public/verify_result.html", {"not_found": True})

	linked = certificate.linked_object
	names = ""
	service_date = None
	if certificate.service_type == Certificate.BAPTISM and linked:
		names = str(linked.person)
		service_date = linked.baptism_date
	elif certificate.service_type == Certificate.DEDICATION and linked:
		names = str(linked.child)
		service_date = linked.dedication_date
	elif certificate.service_type == Certificate.WEDDING and linked:
		names = f"{linked.groom} & {linked.bride}"
		service_date = linked.wedding_date

	marriage_note = marriage_end_note(linked) if certificate.service_type == Certificate.WEDDING else ""
	annulled = (certificate.service_type == Certificate.WEDDING and linked is not None
				and linked.marriage_resolution == Wedding.RESOLUTION_ANNULLED)
	return render(
		request,
		"public/verify_result.html",
		{
			"certificate": certificate,
			"service_type": certificate.service_type,
			"names": names,
			"service_date": service_date,
			# A certificate from an annulled marriage never verifies as valid, even one issued before revocation was automatic.
			"status": "Valid" if certificate.is_valid and not annulled else "Revoked",
			"record_removed": linked is None,
			"marriage_note": marriage_note,
		},
	)


# ---------------------------------------------------------------------------
# Notifications / Activity Log
# ---------------------------------------------------------------------------

@method_decorator([login_required, staff_required], name="dispatch")
class NotificationListView(TemplateView):
	template_name = "admin/notifications.html"

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		user = self.request.user
		cat = self.request.GET.get("cat", "all")
		view = "activity" if self.request.GET.get("view") == "activity" else "notifications"
		qs = ActivityLog.activity_for(user) if view == "activity" else ActivityLog.notifications_for(user)
		qs = qs.select_related("actor")
		if cat != "all":
			qs = qs.filter(category=cat)
		paginator = Paginator(qs, 30)
		context["page_obj"] = paginator.get_page(self.request.GET.get("page"))
		context["active_cat"] = cat
		context["active_view"] = view
		context["categories"] = ActivityLog.CATEGORY_CHOICES
		context["unread_total"] = ActivityLog.notifications_for(user).filter(is_read=False).count()
		return context


@login_required
@staff_required
def mark_notifications_read(request):
	if request.method == "POST":
		# Only what this person is shown: marking read never hides a system item from a system administrator.
		ActivityLog.objects.filter(
			id__in=ActivityLog.notifications_for(request.user).filter(is_read=False).values("id")
		).update(is_read=True)
	return redirect(request.POST.get("next", "admin_notifications"))


@login_required
@staff_required
def admin_ai_reports(request):
	return render(request, "admin/ai_reports.html", {"chat_examples": CHAT_EXAMPLES})


@login_required
@staff_required
def admin_ai_reports_chat_api(request):
	if request.method != "POST":
		return JsonResponse({"error": "POST request required."}, status=405)

	prompt = request.POST.get("prompt", "").strip()
	if not prompt:
		return JsonResponse({"error": "Prompt is required."}, status=400)

	return JsonResponse(answer_system_chat(prompt))


@login_required
@staff_required
def export_certificate_log_pdf(request):
	response = HttpResponse(content_type="application/pdf")
	response["Content-Disposition"] = 'attachment; filename="certificate_log.pdf"'

	pdf = canvas.Canvas(response, pagesize=A4)
	width, height = A4
	y = height - 40

	pdf.setFont("Helvetica-Bold", 14)
	pdf.drawString(40, y, "Church Certificate Log")
	y -= 30
	pdf.setFont("Helvetica", 9)

	for certificate in Certificate.objects.select_related().order_by("-issued_date", "-created_at"):
		if y < 50:
			pdf.showPage()
			y = height - 40
			pdf.setFont("Helvetica", 9)

		status = "Valid" if certificate.is_valid else "Revoked"
		pdf.drawString(40, y, str(certificate.certificate_number))
		pdf.drawString(180, y, str(certificate.service_type))
		pdf.drawString(290, y, str(certificate.issued_date))
		pdf.drawString(380, y, status)
		y -= 14

	pdf.save()
	return response


@login_required
@staff_required
def export_services_csv(request):
	def _to_int(value, fallback):
		try:
			return int(value)
		except (TypeError, ValueError):
			return fallback

	current_year = timezone.now().year
	start_year = _to_int(request.GET.get("start_year"), current_year - 4)
	end_year = _to_int(request.GET.get("end_year"), current_year)
	if start_year > end_year:
		start_year, end_year = end_year, start_year

	response = HttpResponse(content_type="text/csv")
	response["Content-Disposition"] = 'attachment; filename="services_export.csv"'
	writer = csv.writer(response)
	writer.writerow(["Report Range", f"{start_year}-{end_year}"])
	writer.writerow(["Generated On", timezone.localdate().isoformat()])
	writer.writerow([])
	writer.writerow(["Type", "Name", "Date", "Status"])

	for baptism in Baptism.objects.select_related("person").filter(request_date__year__gte=start_year, request_date__year__lte=end_year):
		writer.writerow(["Baptism", str(baptism.person), baptism.baptism_date or baptism.request_date, baptism.status])
	for dedication in BabyDedication.objects.select_related("child").filter(request_date__year__gte=start_year, request_date__year__lte=end_year):
		writer.writerow(["Dedication", str(dedication.child), dedication.dedication_date or dedication.request_date, dedication.status])
	for wedding in Wedding.objects.select_related("groom", "bride").filter(wedding_date__year__gte=start_year, wedding_date__year__lte=end_year):
		writer.writerow(["Wedding", f"{wedding.groom} & {wedding.bride}", wedding.wedding_date, wedding.status])
	return response


@login_required
@staff_required
def export_services_pdf(request):
	def _to_int(value, fallback):
		try:
			return int(value)
		except (TypeError, ValueError):
			return fallback

	current_year = timezone.now().year
	start_year = _to_int(request.GET.get("start_year"), current_year - 4)
	end_year = _to_int(request.GET.get("end_year"), current_year)
	if start_year > end_year:
		start_year, end_year = end_year, start_year

	baptisms = Baptism.objects.select_related("person").filter(request_date__year__gte=start_year, request_date__year__lte=end_year)
	dedications = BabyDedication.objects.select_related("child").filter(request_date__year__gte=start_year, request_date__year__lte=end_year)
	weddings = Wedding.objects.select_related("groom", "bride").filter(wedding_date__year__gte=start_year, wedding_date__year__lte=end_year)

	rows = []
	for baptism in baptisms:
		rows.append(("Baptism", str(baptism.person), str(baptism.baptism_date or baptism.request_date), baptism.status))
	for dedication in dedications:
		rows.append(("Dedication", str(dedication.child), str(dedication.dedication_date or dedication.request_date), dedication.status))
	for wedding in weddings:
		rows.append(("Wedding", f"{wedding.groom} & {wedding.bride}", str(wedding.wedding_date), wedding.status))

	response = HttpResponse(content_type="application/pdf")
	response["Content-Disposition"] = 'attachment; filename="services_export.pdf"'

	pdf = canvas.Canvas(response, pagesize=A4)
	width, height = A4

	y = height - 40
	pdf.setFont("Helvetica-Bold", 14)
	pdf.drawString(40, y, "Church Services Report")
	y -= 22
	pdf.setFont("Helvetica", 10)
	pdf.drawString(40, y, f"Report Range: {start_year}-{end_year}")
	y -= 14
	pdf.drawString(40, y, f"Generated On: {timezone.localdate().isoformat()}")
	y -= 24

	pdf.setFont("Helvetica-Bold", 10)
	pdf.drawString(40, y, "Type")
	pdf.drawString(130, y, "Name")
	pdf.drawString(350, y, "Date")
	pdf.drawString(430, y, "Status")
	y -= 14
	pdf.line(40, y, width - 40, y)
	y -= 14

	pdf.setFont("Helvetica", 9)
	if not rows:
		pdf.drawString(40, y, "No records found for selected range.")
	else:
		for record_type, name, service_date, status in rows:
			if y < 50:
				pdf.showPage()
				y = height - 40
				pdf.setFont("Helvetica-Bold", 10)
				pdf.drawString(40, y, "Type")
				pdf.drawString(130, y, "Name")
				pdf.drawString(350, y, "Date")
				pdf.drawString(430, y, "Status")
				y -= 14
				pdf.line(40, y, width - 40, y)
				y -= 14
				pdf.setFont("Helvetica", 9)

			trimmed_name = name if len(name) <= 40 else f"{name[:37]}..."
			pdf.drawString(40, y, record_type)
			pdf.drawString(130, y, trimmed_name)
			pdf.drawString(350, y, service_date)
			pdf.drawString(430, y, status)
			y -= 13

	pdf.save()
	return response


# ---------------------------------------------------------------------------
# Delete review: every deletion goes through here
# ---------------------------------------------------------------------------



@login_required
@staff_required
def admin_delete_review(request, kind, pk):
	if kind not in deletion.KINDS or kind == "user":
		raise Http404
	return _delete_review(request, kind, pk)


def _delete_review(request, kind, pk):
	try:
		obj = deletion.get_record(kind, pk)
	except (ObjectDoesNotExist, ValueError, ValidationError):
		raise Http404
	if kind == "user":
		refusal = _user_delete_refusal(request.user, obj)
		if refusal:
			messages.error(request, refusal)
			return redirect("admin_user_list")
	report = deletion.build_report(kind, obj)
	here = redirect("admin_user_delete" if kind == "user" else "admin_delete_review",
					**({"user_id": pk} if kind == "user" else {"kind": kind, "pk": pk}))

	if request.method == "POST":
		action = request.POST.get("action")
		if action == "deactivate":
			if not report.deactivate_label:
				messages.error(request, "This record cannot be deactivated.")
				return here
			_deactivate_record(obj)
			log(request.user, "deactivate", {"officiant": ActivityLog.CAT_SYSTEM, "user": ActivityLog.CAT_AUTH}.get(kind, ActivityLog.CAT_MEMBER),
				f"{report.kind_label} deactivated: {report.label}.")
			messages.success(request, f"{report.label} was deactivated. It stays on record but is hidden from use.")
			return redirect(deletion.list_url(kind))

		if action == "delete":
			if report.blockers and not request.user.is_superuser:
				messages.error(request, "Finish the steps listed under \"Before it can be deleted\" first. Only a system "
							   "administrator can delete it anyway.")
				return here
			override = bool(report.blockers) and request.POST.get("override") == "on"
			if report.blockers and not override:
				messages.error(request, "Finish the steps listed under \"Before it can be deleted\" first, or tick the "
							   "override box to delete anyway.")
				return here
			reason = request.POST.get("reason", "").strip()
			if len(reason) < 5:
				messages.error(request, "Give a reason for deleting this record (at least 5 characters).")
				return here
			try:
				marital_choices = {
					str(item["person"].id): request.POST.get(f"marital_{item['person'].id}", "Single")
					for item in report.spouses
				}
				deletion.perform_deletion(report, request.user, reason, override=override, marital_choices=marital_choices)
			except (ProtectedError, ValidationError) as exc:
				messages.error(request, f"The record could not be deleted: {exc}")
				return here
			messages.success(request, f"{report.label} was deleted{' by override' if override else ''}. A copy of its "
							 "details is kept in Deleted Records." + (" The people involved were notified." if report.notices else ""))
			return redirect(deletion.list_url(kind))

		messages.error(request, "Invalid action.")
		return here

	return render(request, "admin/delete_review.html", {
		"report": report,
		"can_confirm": request.user.is_superuser or not report.blockers,
		"can_override": request.user.is_superuser,
		"marital_options": deletion.MARITAL_STATUS_OPTIONS,
	})


def _user_delete_refusal(actor, target):
	"""Why `actor` may not even open the delete page for login `target`, or None."""
	if target.pk == actor.pk:
		return "You cannot delete your own account."
	if not _can_manage_account(actor, target):
		return "Only a system administrator (superuser) can change staff and superuser accounts."
	if target.is_superuser and not User.objects.filter(is_superuser=True, is_active=True).exclude(pk=target.pk).exists():
		return "This is the only active system administrator account, so it cannot be deleted."
	return None


@login_required
@staff_required
def admin_user_delete(request, user_id):
	return _delete_review(request, "user", user_id)


def _deactivate_record(obj):
	if isinstance(obj, User):
		obj.is_active = False
		obj.save(update_fields=["is_active"])
		account = getattr(obj, "member_account", None)
		if account is not None and account.person.is_active:
			account.person.is_active = False
			account.person.save(update_fields=["is_active", "updated_at"])
		return
	obj.is_active = False
	obj.save(update_fields=["is_active", "updated_at"])
	account = getattr(obj, "member_account", None) if isinstance(obj, Person) else None
	if account is not None and account.user.is_active:
		account.user.is_active = False
		account.user.save(update_fields=["is_active"])


@login_required
@staff_required
def admin_deleted_records(request):
	if not request.user.is_superuser:
		messages.error(request, "Only a superuser can view deleted records.")
		return redirect("admin_dashboard")
	records = DeletedRecord.objects.select_related("deleted_by")
	query = request.GET.get("q", "").strip()
	if query:
		records = records.filter(Q(record_label__icontains=query) | Q(record_type__icontains=query) | Q(reason__icontains=query))
	page_obj = Paginator(records, 20).get_page(request.GET.get("page"))
	return render(request, "admin/deleted_records.html", {"page_obj": page_obj, "q": query})


@login_required
def contact_check(request):
	"""Live check behind every phone and email box: is this value already someone else's?"""
	owner = request.GET.get("owner", "").strip()
	person = user = officiant = None
	for part in filter(None, owner.split(",")):
		kind, _, value = part.partition(":")
		if kind == "me":
			user = request.user
		elif kind == "person" and value:
			person = Person.objects.filter(id=value).first() if _is_uuid(value) else None
		elif kind == "officiant" and value:
			officiant = Officiant.objects.filter(id=value).first() if _is_uuid(value) else None
		elif kind == "user" and value.isdigit() and request.user.is_staff:
			user = User.objects.filter(id=int(value)).first()
	phone = request.GET.get("phone", "").strip()[:30]
	phone_error = _validate_phone(phone) if phone else None
	errors = contact_errors(
		phone=None if phone_error else phone, email=request.GET.get("email", "").strip()[:254],
		person=person, user=user, officiant=officiant,
	)
	if request.user.is_staff:
		holders = {"phone": lambda: phone_holder(phone, person=person, user=user, officiant=officiant),
				   "email": lambda: email_holder(request.GET.get("email", "").strip(), person=person, user=user,
												 officiant=officiant)}
		for kind in ("phone", "email"):
			if errors.get(kind):
				holder = holders[kind]()
				if holder is not None:
					errors[kind] = f"This {'phone number' if kind == 'phone' else 'email address'} is already used by {holder}."
	saved_as = ""
	if phone and not phone_error:
		saved_as = f"Saved as {format_phone(phone)}"
		country = phone_country(phone)
		if country:
			saved_as += f" ({country})"
	return JsonResponse({"phone": phone_error or errors.get("phone", ""), "email": errors.get("email", ""),
						 "phone_saved_as": saved_as})


def _is_uuid(value):
	try:
		uuid.UUID(str(value))
	except ValueError:
		return False
	return True
