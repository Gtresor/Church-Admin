import logging
from html.parser import HTMLParser

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.urls import reverse

logger = logging.getLogger(__name__)


def _strip_tags(html):
    class _S(HTMLParser):
        def __init__(self):
            super().__init__()
            self.parts = []

        def handle_data(self, d):
            self.parts.append(d)

    p = _S()
    p.feed(html)
    return " ".join(p.parts)


def _send(subject, to_email, template_name, context):
    """Fire-and-forget email. Logs failures, never raises. Returns True when the email was handed to the mail server."""
    if not to_email:
        return False
    try:
        html = render_to_string(f"emails/{template_name}.html", context)
        msg = EmailMultiAlternatives(
            subject=subject,
            body=_strip_tags(html),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[to_email],
        )
        msg.attach_alternative(html, "text/html")
        msg.send()
    except Exception:
        logger.exception("Email send failed: %s → %s", template_name, to_email)
        return False
    return True


# ---------------------------------------------------------------------------
# Account notifications
# ---------------------------------------------------------------------------

def send_welcome(person, username, temp_password=None):
    """Welcome email on account creation. Pass temp_password when admin creates the account."""
    _send(
        subject="Welcome to New Life Bible Church — Your Account is Ready",
        to_email=person.email,
        template_name="welcome",
        context={
            "name": person.first_name,
            "username": username,
            "temp_password": temp_password,
            "login_url": _link("login"),
        },
    )


def send_signup_code(person, code, minutes=10):
    """One-time code that proves the person signing up owns this member record's email. Returns True if sent."""
    return _send(
        subject=f"{code} is your New Life Bible Church sign-up code",
        to_email=person.email,
        template_name="signup_code",
        context={"name": person.first_name, "code": code, "minutes": minutes},
    )


def notify_admin_data_request(name, what, details):
    """Tell the office a member asked to correct, delete or ask about their personal data."""
    _send(
        subject=f"Data protection request from {name}",
        to_email=getattr(settings, "STAFF_NOTIFICATION_EMAIL", ""),
        template_name="admin_data_request",
        context={"name": name, "what": what, "details": details},
    )


ACCOUNT_WELCOME = {
    "member": ("Your member account has been created and you now have access to the member portal, where you can "
               "request services, follow your requests and download your certificates.", "My Profile", "Go to Member Portal"),
    "pastor": ("Your pastor account has been created. In the pastor portal you can see the services you are assigned to, "
               "accept or decline them, record your unavailable dates and manage pre-marital counselling.",
               "My Account", "Go to Pastor Portal"),
    "staff": ("Your church office account has been created. You can now manage members, requests, schedules and "
              "certificates in the administration portal.", "My Profile", "Go to Administration Portal"),
    "superuser": ("Your system administrator account has been created. Besides the church office pages, you can manage "
                  "staff accounts, backups and the sign-in history.", "My Profile", "Go to Administration Portal"),
}


def send_account_welcome(user, temp_password, kind):
    """Welcome email for an account the church office created, with the temporary password. Returns True if sent."""
    text, profile_page, button = ACCOUNT_WELCOME.get(kind, ACCOUNT_WELCOME["member"])
    return _send(
        subject="Welcome to New Life Bible Church — Your Account is Ready",
        to_email=user.email,
        template_name="welcome",
        context={
            "name": user.first_name or user.username, "username": user.username, "temp_password": temp_password,
            "login_url": _link("login"), "account_text": text, "profile_page": profile_page, "button_label": button,
        },
    )


# ---------------------------------------------------------------------------
# Wedding notifications
# ---------------------------------------------------------------------------

def notify_admin_new_wedding_request(wrequest, review_url):
    """Notify admin staff of a new pending wedding request."""
    to = getattr(settings, "STAFF_NOTIFICATION_EMAIL", "")
    if not to:
        return
    submitter_name = f"{wrequest.submitter.first_name} {wrequest.submitter.last_name}".strip()
    _send(
        subject=f"New Wedding Request — {submitter_name}",
        to_email=to,
        template_name="admin_new_wedding",
        context={"wrequest": wrequest, "review_url": review_url, "submitter_name": submitter_name},
    )


def notify_admin_wedding_cancelled(wrequest):
    """Notify admin staff that a member withdrew their wedding request."""
    to = getattr(settings, "STAFF_NOTIFICATION_EMAIL", "")
    if not to:
        return
    name = f"{wrequest.submitter.first_name} {wrequest.submitter.last_name}".strip()
    _send(
        subject=f"Wedding Request Withdrawn — {name}",
        to_email=to,
        template_name="wedding_cancelled_admin",
        context={"wrequest": wrequest, "name": name},
    )


def send_wedding_approved(wrequest):
    """Notify submitter their wedding request was approved."""
    _send(
        subject="Your Wedding Request Has Been Approved",
        to_email=wrequest.submitter.email,
        template_name="wedding_approved",
        context={"wrequest": wrequest, "name": wrequest.submitter.first_name},
    )


def send_wedding_rejected(wrequest):
    """Notify submitter their wedding request was declined."""
    _send(
        subject="Update on Your Wedding Request",
        to_email=wrequest.submitter.email,
        template_name="wedding_rejected",
        context={"wrequest": wrequest, "name": wrequest.submitter.first_name},
    )


def send_wedding_scheduled(wedding, rescheduled=False):
    """Notify both groom and bride that the wedding date has been confirmed (or moved)."""
    date_str = wedding.wedding_date.strftime("%d %B %Y") if wedding.wedding_date else "TBD"
    if wedding.wedding_date and wedding.wedding_time:
        date_str += f" at {wedding.wedding_time:%H:%M}"
    for person in [wedding.groom, wedding.bride]:
        if person and person.email:
            _send(
                subject="Your Wedding Has Been Rescheduled" if rescheduled else "Your Wedding Has Been Scheduled",
                to_email=person.email,
                template_name="wedding_scheduled",
                context={"wedding": wedding, "name": person.first_name, "date_str": date_str, "rescheduled": rescheduled},
            )


# ---------------------------------------------------------------------------
# Baptism notifications
# ---------------------------------------------------------------------------

def notify_admin_new_baptism(baptism, review_url):
    """Notify admin of a new baptism request."""
    to = getattr(settings, "STAFF_NOTIFICATION_EMAIL", "")
    if not to:
        return
    name = f"{baptism.person.first_name} {baptism.person.last_name}".strip()
    _send(
        subject=f"New Baptism Request — {name}",
        to_email=to,
        template_name="admin_new_baptism",
        context={"baptism": baptism, "review_url": review_url, "name": name},
    )


def send_baptism_status(baptism, action):
    """Notify member of a baptism status change."""
    to = baptism.person.email
    if not to:
        return
    labels = {
        "approve": ("Baptism Request Approved", "approved"),
        "reject": ("Update on Your Baptism Request", "declined"),
        "cancel": ("Update on Your Baptism Request", "cancelled"),
        "schedule": ("Your Baptism Has Been Scheduled", "scheduled"),
        "reschedule": ("Your Baptism Has Been Rescheduled", "rescheduled"),
        "complete": ("Baptism Record Updated", "completed"),
    }
    subject, status_label = labels.get(action, ("Update on Your Baptism Request", action))
    _send(
        subject=subject,
        to_email=to,
        template_name="baptism_status",
        context={"baptism": baptism, "name": baptism.person.first_name, "status_label": status_label},
    )


# ---------------------------------------------------------------------------
# Baby dedication notifications
# ---------------------------------------------------------------------------

def notify_admin_new_dedication(dedication, review_url):
    """Notify admin of a new baby dedication request."""
    to = getattr(settings, "STAFF_NOTIFICATION_EMAIL", "")
    if not to:
        return
    child_name = f"{dedication.child.first_name} {dedication.child.last_name}".strip()
    _send(
        subject=f"New Baby Dedication Request — {child_name}",
        to_email=to,
        template_name="admin_new_dedication",
        context={"dedication": dedication, "review_url": review_url, "child_name": child_name},
    )


def send_dedication_status(dedication, action):
    """Email each parent who has an email address about a dedication status change."""
    labels = {
        "approve": ("Baby Dedication Request Approved", "approved"),
        "reject": ("Update on Your Baby Dedication Request", "declined"),
        "cancel": ("Update on Your Baby Dedication Request", "cancelled"),
        "schedule": ("Baby Dedication Has Been Scheduled", "scheduled"),
        "reschedule": ("Baby Dedication Has Been Rescheduled", "rescheduled"),
        "complete": ("Baby Dedication Record Updated", "completed"),
    }
    subject, status_label = labels.get(action, ("Update on Your Baby Dedication Request", action))
    child_name = f"{dedication.child.first_name} {dedication.child.last_name}".strip()
    sent_to = set()
    for parent in (dedication.father, dedication.mother):
        to = (parent.email or "").strip().lower() if parent else ""
        if not to or to in sent_to:
            continue
        sent_to.add(to)
        _send(
            subject=subject,
            to_email=to,
            template_name="dedication_status",
            context={
                "dedication": dedication,
                "child_name": child_name,
                "status_label": status_label,
                "name": parent.first_name,
            },
        )


# ---------------------------------------------------------------------------
# Pastor (officiant) and counselling notifications
# ---------------------------------------------------------------------------

def notify_admin_officiant_declined(officiant, kind, record, reason, review_url):
    """Tell the church office that a pastor declined a service, so it can be reassigned."""
    to = getattr(settings, "STAFF_NOTIFICATION_EMAIL", "")
    if not to:
        return
    when = getattr(record, "baptism_date", None) or getattr(record, "dedication_date", None) or getattr(record, "wedding_date", None)
    _send(
        subject=f"Officiant needed — {officiant} declined the {kind} of {record}",
        to_email=to,
        template_name="admin_officiant_declined",
        context={"officiant": officiant, "kind": kind, "record": record, "reason": reason,
                 "when": when, "review_url": review_url},
    )


def send_officiant_update(officiant, subject, message, details=None):
    """Email a pastor about an assignment, a change or a cancellation."""
    user = getattr(officiant, "user", None) if officiant else None
    to = (user.email or "").strip() if user else ""
    if not to:
        return
    _send(
        subject=subject,
        to_email=to,
        template_name="officiant_update",
        context={"name": str(officiant), "message": message, "details": details or []},
    )


def send_counselling_update(session, message):
    """Email both partners about a counselling session being booked, moved or cancelled."""
    wedding = session.wedding
    sent = set()
    for person in (wedding.groom, wedding.bride):
        to = (person.email or "").strip().lower() if person else ""
        if not to or to in sent:
            continue
        sent.add(to)
        _send(
            subject="Pre-marital counselling session",
            to_email=to,
            template_name="counselling_session",
            context={"name": person.first_name, "session": session, "message": message},
        )


# ---------------------------------------------------------------------------
# Member updates (wedding, counselling, certificates)
# ---------------------------------------------------------------------------

NOT_MINE = "If you did not do this, contact the church office straight away."


def _link(url_name):
    return getattr(settings, "SITE_BASE_URL", "http://127.0.0.1:8000").rstrip("/") + reverse(url_name)


def _email_people(people, subject, message, details=None, button=None, note=None, warning=None):
    """Send the same update to each person once (people sharing an address get one email)."""
    sent = set()
    for person in people:
        to = (getattr(person, "email", "") or "").strip()
        if not to or to.lower() in sent:
            continue
        sent.add(to.lower())
        _send(subject=subject, to_email=to, template_name="member_update", context={
            "name": person.first_name or str(person), "message": message, "details": details or [],
            "button_label": button[0] if button else "", "button_url": button[1] if button else "",
            "note": note, "warning": warning,
        })


def _date(value):
    return value.strftime("%d %B %Y") if value else "Not set"


def send_wedding_cancelled(wedding, reason, planned_date=None):
    _email_people(
        (wedding.groom, wedding.bride), "Your wedding has been cancelled",
        "The church office has cancelled your wedding.",
        details=[("Couple", f"{wedding.groom} & {wedding.bride}"),
                 ("Planned date", _date(planned_date or wedding.wedding_date)),
                 ("Reason", reason or "Not given")],
        note="Please contact the church office if you have questions or would like to plan a new date.",
    )


def send_wedding_declined(wedding, reason, planned_date=None):
    _email_people(
        (wedding.groom, wedding.bride), "Update on your wedding request",
        "After further review, the church office is unable to go ahead with your wedding.",
        details=[("Couple", f"{wedding.groom} & {wedding.bride}"),
                 ("Planned date", _date(planned_date or wedding.wedding_date)),
                 ("Reason", reason or "Not given")],
        note="Please contact the church office if you have questions about this decision.",
    )


def send_wedding_reopened(wedding):
    _email_people(
        (wedding.groom, wedding.bride), "Your wedding has been approved again",
        "Good news: the church office has approved your wedding again. They will let you know the new date and officiant.",
        details=[("Couple", f"{wedding.groom} & {wedding.bride}")],
        note="Please contact the church office if you have questions.",
    )


def send_wedding_request_cancelled(wrequest, reason):
    _email_people(
        (wrequest.submitter, wrequest.partner), "Your wedding request has been cancelled",
        "The church office has cancelled your wedding request.",
        details=[("Reason", reason or "Not given")],
        note="Please contact the church office if you have questions or would like to submit a new request.",
    )


def send_marriage_recorded(wedding):
    _email_people(
        (wedding.groom, wedding.bride), "Congratulations! Your marriage has been recorded",
        "Congratulations! Your marriage has been recorded in the church's marriage register.",
        details=[("Couple", f"{wedding.groom} & {wedding.bride}"), ("Wedding date", _date(wedding.wedding_date)),
                 ("Register number", wedding.register_number or "Not set"),
                 ("Officiating pastor", str(wedding.officiant_obj) if wedding.officiant_obj else (wedding.officiant or "Not set"))],
        note="Your marriage certificate will be issued by the church office. May God bless your marriage.",
    )


def send_counselling_complete(wedding):
    _email_people(
        (wedding.groom, wedding.bride), "Pre-marital counselling complete",
        "Your counselling pastor has signed off your pre-marital counselling. This step of your wedding preparation is complete.",
        details=[("Couple", f"{wedding.groom} & {wedding.bride}"),
                 ("Counselling pastor", str(wedding.counselling_pastor) if wedding.counselling_pastor else "Not set")],
    )


def send_certificate_ready(certificate, people, about):
    """Tell the people on a record that its certificate has been issued. `about` names the service and person."""
    _email_people(
        people, f"Your {certificate.service_type.lower()} certificate is ready",
        f"The {about} certificate has been issued.",
        details=[("Certificate number", certificate.certificate_number), ("Issued on", _date(certificate.issued_date))],
        button=("Open my certificates", _link("member_certificate_list")),
        note="Members can download it from the member portal. You can also collect a printed copy at the church office. "
             "Anyone can check that it is genuine with its certificate number on the church's verification page.",
    )


# ---------------------------------------------------------------------------
# Account security
# ---------------------------------------------------------------------------

def _account_name(user):
    return user.first_name or user.username


def send_password_changed(user):
    _send(subject="Your password was changed", to_email=user.email, template_name="member_update", context={
        "name": _account_name(user),
        "message": f"The password of your account {user.username} was changed. If the church office set a temporary "
                   "password for you, sign in with it and change it straight away to one only you know.",
        "warning": NOT_MINE, "button_label": "Sign in", "button_url": _link("login"),
        "note": "For your security we tell you every time your password changes.",
    })


def send_email_changed(user, old_email):
    """Sent to the OLD address, so the owner notices if someone else changed it."""
    _send(subject="Your account email address was changed", to_email=old_email, template_name="member_update", context={
        "name": _account_name(user),
        "message": f"The email address of your account {user.username} was changed from this address to "
                   f"{user.email or 'no address'}. Emails from the church will now go to the new address.",
        "warning": NOT_MINE,
        "note": "For your security we tell your previous address whenever it changes.",
    })


def send_login_locked(user, minutes):
    _send(subject="Sign-in paused after several wrong passwords", to_email=user.email, template_name="member_update", context={
        "name": _account_name(user),
        "message": f"Someone entered the wrong password for your account {user.username} several times, so signing in "
                   f"is paused for {minutes} minutes. If it was you, wait and try again, or choose a new password.",
        "warning": "If it was not you, someone may be trying to get into your account: choose a new password and tell "
                   "the church office.",
        "button_label": "Choose a new password", "button_url": _link("password_reset"),
    })


def send_dedication_update(dedication, subject, message, exclude=None, note=None):
    """Email the child's parents who gave an email address about the progress of a dedication request."""
    parents = [p for p in (dedication.father, dedication.mother) if p is not None and p != exclude]
    _email_people(
        parents, subject, message,
        details=[("Child", str(dedication.child)), ("Status", dedication.status),
                 ("Dedication date", _date(dedication.dedication_date) if dedication.dedication_date else "To be set by the church")],
        note=note or "Members can follow the request in the member portal. For questions, contact the church office.",
    )


def send_record_removed(person, text):
    """Tell a person by email that an open request concerning them was removed by the church office."""
    _email_people([person], "A request was removed by the church office", text)
