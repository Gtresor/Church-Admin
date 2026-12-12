import tempfile
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from base.models import age_on
from base.models import (
    ActivityLog,
    AvailableSlot,
    BabyDedication,
    Baptism,
    BaptismStatusHistory,
    BlackoutDate,
    Certificate,
    CounsellingSession,
    DeletedRecord,
    LoginEvent,
    MemberAccount,
    MemberNotification,
    Officiant,
    OfficiantUnavailability,
    Person,
    RegisterCounter,
    SacramentStatus,
    Wedding,
    WeddingRequest,
    WeddingStatusHistory,
)
from base.services import deletion


class CertificateAuthenticationTests(TestCase):
    def setUp(self):
        admin = User.objects.create_user(
            username="certificate-admin",
            password="test-password",
            is_staff=True,
        )
        self.client.force_login(admin)
        person = Person.objects.create(
            first_name="Alex",
            last_name="Member",
            gender="Male",
            date_of_birth=date(1990, 1, 1),
        )
        baptism = Baptism.objects.create(person=person)
        self.certificate = Certificate.objects.create(
            certificate_number="CHR-TEST-123",
            service_type=Certificate.BAPTISM,
            content_type=ContentType.objects.get_for_model(Baptism),
            object_id=baptism.id,
            design_template="baptism_og",
        )

    def test_authentication_reports_a_valid_certificate(self):
        response = self.client.post(
            reverse("admin_certificate_authenticate"),
            {"certificate_number": self.certificate.certificate_number},
            follow=True,
        )

        self.assertContains(response, "Certificate record found. It is currently valid.")

    def test_authentication_reports_a_revoked_certificate(self):
        self.certificate.is_valid = False
        self.certificate.revoked_reason = "Issued in error."
        self.certificate.save(update_fields=["is_valid", "revoked_reason", "updated_at"])

        response = self.client.post(
            reverse("admin_certificate_authenticate"),
            {"certificate_number": self.certificate.certificate_number},
            follow=True,
        )

        self.assertContains(response, "Certificate record found, but it has been revoked.")

    def test_authentication_reports_an_unknown_certificate(self):
        response = self.client.post(
            reverse("admin_certificate_authenticate"),
            {"certificate_number": "NOT-A-REAL-CERTIFICATE"},
            follow=True,
        )

        self.assertContains(response, "Certificate Not Found")


class AdminSchedulingTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="scheduling-admin",
            password="test-password",
            is_staff=True,
        )
        self.client.force_login(self.admin)

    def test_add_slot_does_not_raise_name_error(self):
        slot_date = timezone.localdate() + timedelta(days=7)

        response = self.client.post(
            reverse("admin_scheduling"),
            {
                "action": "add_slot",
                "activity_type": AvailableSlot.ACTIVITY_BAPTISM,
                "date": slot_date.isoformat(),
                "time": "",
            },
        )

        self.assertRedirects(response, reverse("admin_scheduling"))
        self.assertTrue(
            AvailableSlot.objects.filter(
                activity_type=AvailableSlot.ACTIVITY_BAPTISM,
                date=slot_date,
            ).exists()
        )

    def test_bulk_create_respects_blackout_dates(self):
        start_date = timezone.localdate() + timedelta(days=14)
        end_date = start_date + timedelta(days=1)
        BlackoutDate.objects.create(
            date=start_date,
            activity_type=AvailableSlot.ACTIVITY_BAPTISM,
            reason="Maintenance",
        )

        response = self.client.post(
            reverse("admin_scheduling"),
            {
                "action": "bulk_create",
                "activity_type": AvailableSlot.ACTIVITY_BAPTISM,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            },
        )

        self.assertRedirects(response, reverse("admin_scheduling"))
        self.assertFalse(
            AvailableSlot.objects.filter(
                activity_type=AvailableSlot.ACTIVITY_BAPTISM,
                date=start_date,
            ).exists()
        )
        self.assertTrue(
            AvailableSlot.objects.filter(
                activity_type=AvailableSlot.ACTIVITY_BAPTISM,
                date=end_date,
            ).exists()
        )


class AdminRequestReasonTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin",
            password="test-password",
            is_staff=True,
        )
        self.client.force_login(self.admin)
        self.person = Person.objects.create(
            first_name="Alex",
            last_name="Member",
            gender="Male",
            date_of_birth=date(1990, 1, 1),
        )
        self.partner = Person.objects.create(
            first_name="Jordan",
            last_name="Partner",
            gender="Female",
            date_of_birth=date(1991, 1, 1),
        )
        self.baptism = Baptism.objects.create(person=self.person)
        self.dedication = BabyDedication.objects.create(
            child=Person.objects.create(
                first_name="Casey",
                last_name="Child",
                gender="Other",
                date_of_birth=date(2020, 1, 1),
                is_child_profile=True,
            ),
            father=self.person,
            mother=self.partner,
        )
        # Weddings start at Approved (created when a request is approved).
        self.wedding = Wedding.objects.create(
            groom=self.person,
            bride=self.partner,
            status=SacramentStatus.APPROVED,
        )
        self.wedding_request = WeddingRequest.objects.create(
            submitter=self.person,
            partner=self.partner,
            submitter_role="groom",
        )

    def test_baptism_rejection_requires_a_reason(self):
        response = self.client.post(
            reverse("admin_baptism_review", args=[self.baptism.id]),
            {"action": "reject", "admin_comment": "  "},
        )

        self.assertRedirects(
            response,
            reverse("admin_baptism_review", args=[self.baptism.id]),
        )
        self.baptism.refresh_from_db()
        self.assertEqual(self.baptism.status, SacramentStatus.PENDING)
        self.assertEqual(self.baptism.admin_comment, "")

    def test_cancel_endpoints_require_a_reason(self):
        cases = (
            (
                "admin_baptism_cancel",
                self.baptism,
                "admin_baptism_list",
            ),
            (
                "admin_dedication_cancel",
                self.dedication,
                "admin_dedication_list",
            ),
            (
                "admin_wedding_cancel",
                self.wedding,
                "admin_wedding_list",
            ),
        )

        for endpoint, record, list_endpoint in cases:
            with self.subTest(endpoint=endpoint):
                original_status = record.status
                response = self.client.post(
                    reverse(endpoint, args=[record.id]),
                    {"admin_comment": ""},
                )
                self.assertRedirects(response, reverse(list_endpoint))
                record.refresh_from_db()
                self.assertEqual(record.status, original_status)
                self.assertEqual(record.admin_comment, "")

                response = self.client.post(
                    reverse(endpoint, args=[record.id]),
                    {"admin_comment": "Cancelled by administration."},
                )
                self.assertRedirects(response, reverse(list_endpoint))
                record.refresh_from_db()
                self.assertEqual(record.status, SacramentStatus.CANCELLED)
                self.assertEqual(record.admin_comment, "Cancelled by administration.")

    def test_wedding_request_rejection_and_cancellation_require_reasons(self):
        review_url = reverse(
            "admin_wedding_request_review",
            args=[self.wedding_request.id],
        )

        for action in ("reject", "cancel"):
            with self.subTest(action=action):
                response = self.client.post(
                    review_url,
                    {"action": action, "admin_comment": ""},
                )
                self.assertRedirects(response, review_url)
                self.wedding_request.refresh_from_db()
                self.assertEqual(
                    self.wedding_request.status,
                    SacramentStatus.PENDING,
                )
                self.assertEqual(self.wedding_request.admin_comment, "")

        response = self.client.post(
            review_url,
            {"action": "cancel", "admin_comment": "Service arrangements changed."},
        )
        self.assertRedirects(response, reverse("admin_wedding_list"))
        self.wedding_request.refresh_from_db()
        self.assertEqual(self.wedding_request.status, SacramentStatus.CANCELLED)
        self.assertEqual(
            self.wedding_request.admin_comment,
            "Service arrangements changed.",
        )


class MemberRequestDeletionTests(TestCase):
    def setUp(self):
        self.requester = User.objects.create_user(username="requester", password="pw")
        self.requester_person = Person.objects.create(
            first_name="Jamie",
            last_name="Requester",
            gender="Female",
            date_of_birth=date(1990, 1, 1),
            is_member=True,
        )
        MemberAccount.objects.create(user=self.requester, person=self.requester_person)
        self.client.force_login(self.requester)

    def test_member_can_delete_pending_or_rejected_baptism_request(self):
        for status in (SacramentStatus.PENDING, SacramentStatus.REJECTED):
            with self.subTest(status=status):
                baptism = Baptism.objects.create(person=self.requester_person, status=status)
                status_response = self.client.get(reverse("member_baptism_status"))
                self.assertContains(status_response, "Delete Request")

                response = self.client.post(reverse("member_baptism_delete"))

                self.assertRedirects(response, reverse("member_dashboard"))
                self.assertFalse(Baptism.objects.filter(id=baptism.id).exists())
                archived = DeletedRecord.objects.get(record_id=str(baptism.id))
                self.assertEqual(archived.deleted_by, self.requester)

    def test_member_cannot_delete_approved_baptism_request(self):
        baptism = Baptism.objects.create(
            person=self.requester_person,
            status=SacramentStatus.APPROVED,
        )

        response = self.client.post(reverse("member_baptism_delete"))

        self.assertRedirects(response, reverse("member_baptism_status"))
        self.assertTrue(Baptism.objects.filter(id=baptism.id).exists())
        self.assertNotContains(
            self.client.get(reverse("member_baptism_status")),
            "Delete Request",
        )

    def test_only_wedding_submitter_can_delete_pending_or_rejected_request(self):
        partner = Person.objects.create(
            first_name="Alex",
            last_name="Partner",
            gender="Male",
            date_of_birth=date(1990, 1, 1),
            is_member=True,
        )
        other_user = User.objects.create_user(username="partner", password="pw")
        MemberAccount.objects.create(user=other_user, person=partner)
        for status in (SacramentStatus.PENDING, SacramentStatus.REJECTED):
            with self.subTest(status=status):
                wrequest = WeddingRequest.objects.create(
                    submitter=self.requester_person,
                    partner=partner,
                    submitter_role="bride",
                    status=status,
                )

                status_response = self.client.get(
                    reverse("member_wedding_status", args=[wrequest.id])
                )
                self.assertContains(status_response, "Delete Request")
                response = self.client.post(
                    reverse("member_wedding_delete", args=[wrequest.id])
                )

                self.assertRedirects(response, reverse("member_dashboard"))
                self.assertFalse(WeddingRequest.objects.filter(id=wrequest.id).exists())

        protected = WeddingRequest.objects.create(
            submitter=self.requester_person,
            partner=partner,
            submitter_role="bride",
            status=SacramentStatus.APPROVED,
        )
        response = self.client.post(
            reverse("member_wedding_delete", args=[protected.id])
        )
        self.assertRedirects(
            response,
            reverse("member_wedding_status", args=[protected.id]),
        )
        self.assertTrue(WeddingRequest.objects.filter(id=protected.id).exists())
        self.assertNotContains(
            self.client.get(reverse("member_wedding_status", args=[protected.id])),
            "Delete Request",
        )

        self.client.force_login(other_user)
        response = self.client.post(
            reverse("member_wedding_delete", args=[protected.id])
        )
        self.assertEqual(response.status_code, 404)

    def test_only_dedication_requester_can_delete_pending_or_rejected_request(self):
        other_parent = Person.objects.create(
            first_name="Taylor",
            last_name="Parent",
            gender="Male",
            date_of_birth=date(1988, 1, 1),
            is_member=True,
        )
        child = Person.objects.create(
            first_name="Casey",
            last_name="Child",
            gender="Other",
            date_of_birth=date(2020, 1, 1),
            is_child_profile=True,
        )
        other_user = User.objects.create_user(username="other-parent", password="pw")
        MemberAccount.objects.create(user=other_user, person=other_parent)
        for status in (SacramentStatus.PENDING, SacramentStatus.REJECTED):
            with self.subTest(status=status):
                dedication = BabyDedication.objects.create(
                    child=child,
                    father=other_parent,
                    mother=self.requester_person,
                    requested_by=self.requester_person,
                    status=status,
                )

                self.client.force_login(other_user)
                unauthorized = self.client.post(
                    reverse("member_dedication_delete", args=[dedication.id])
                )
                self.assertEqual(unauthorized.status_code, 404)
                self.assertTrue(BabyDedication.objects.filter(id=dedication.id).exists())
                self.client.force_login(self.requester)
                status_response = self.client.get(
                    reverse("member_dedication_status", args=[dedication.id])
                )
                self.assertContains(status_response, "Delete Request")
                response = self.client.post(
                    reverse("member_dedication_delete", args=[dedication.id])
                )

                self.assertRedirects(response, reverse("member_dashboard"))
                self.assertFalse(BabyDedication.objects.filter(id=dedication.id).exists())

        protected = BabyDedication.objects.create(
            child=child,
            father=other_parent,
            mother=self.requester_person,
            requested_by=self.requester_person,
            status=SacramentStatus.APPROVED,
        )
        self.client.force_login(other_user)
        response = self.client.post(
            reverse("member_dedication_delete", args=[protected.id])
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(BabyDedication.objects.filter(id=protected.id).exists())


class BaptismProcessTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username="baptism-admin", password="pw", is_staff=True)
        self.person = Person.objects.create(
            first_name="Sam",
            last_name="Candidate",
            gender="Male",
            date_of_birth=date(1995, 5, 5),
            is_member=True,
        )
        self.baptism = Baptism.objects.create(person=self.person)

    def _set_status(self, status, baptism_date=None):
        self.baptism.status = status
        self.baptism.baptism_date = baptism_date
        self.baptism.save()

    def test_cancelled_baptism_can_be_deleted(self):
        self._set_status(SacramentStatus.CANCELLED)
        self.client.force_login(self.admin)

        self.admin.is_superuser = True
        self.admin.save()

        response = self.client.post(
            reverse("admin_delete_review", args=["baptism", self.baptism.id]),
            {"action": "delete", "reason": "Duplicate request"},
        )

        self.assertRedirects(response, reverse("admin_baptism_list"))
        self.assertFalse(Baptism.objects.filter(id=self.baptism.id).exists())

    def test_cancelled_baptism_with_certificate_is_not_deleted(self):
        self._set_status(SacramentStatus.CANCELLED)
        Certificate.objects.create(
            certificate_number="CHR-TEST-DEL",
            service_type=Certificate.BAPTISM,
            content_type=ContentType.objects.get_for_model(Baptism),
            object_id=self.baptism.id,
            design_template="baptism_og",
        )
        self.client.force_login(self.admin)

        self.admin.is_superuser = True
        self.admin.save()

        self.client.post(
            reverse("admin_delete_review", args=["baptism", self.baptism.id]),
            {"action": "delete", "reason": "Duplicate request"},
        )

        self.assertTrue(Baptism.objects.filter(id=self.baptism.id).exists())

    def test_completed_baptism_cannot_be_cancelled(self):
        self._set_status(SacramentStatus.COMPLETED, timezone.localdate())
        self.client.force_login(self.admin)

        self.client.post(
            reverse("admin_baptism_cancel", args=[self.baptism.id]),
            {"admin_comment": "Mistake"},
        )
        self.client.post(
            reverse("admin_baptism_review", args=[self.baptism.id]),
            {"action": "cancel", "admin_comment": "Mistake"},
        )

        self.baptism.refresh_from_db()
        self.assertEqual(self.baptism.status, SacramentStatus.COMPLETED)

    def test_rejected_member_can_resubmit(self):
        self._set_status(SacramentStatus.REJECTED)
        member = User.objects.create_user(username="sam", password="pw")
        MemberAccount.objects.create(user=member, person=self.person)
        self.client.force_login(member)

        response = self.client.post(reverse("member_baptism_request"), {})

        self.assertRedirects(response, reverse("member_dashboard"))
        self.baptism.refresh_from_db()
        self.assertEqual(self.baptism.status, SacramentStatus.PENDING)

    def test_pending_member_cannot_resubmit(self):
        member = User.objects.create_user(username="sam", password="pw")
        MemberAccount.objects.create(user=member, person=self.person)
        self.baptism.admin_comment = "Keep"
        self.baptism.save()
        self.client.force_login(member)

        self.client.post(reverse("member_baptism_request"), {})

        self.baptism.refresh_from_db()
        self.assertEqual(self.baptism.admin_comment, "Keep")

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_future_baptism_cannot_be_completed_but_its_certificate_can_be_printed(self):
        future = timezone.localdate() + timedelta(days=10)
        self._set_status(SacramentStatus.SCHEDULED, future)
        self.client.force_login(self.admin)

        self.client.post(
            reverse("admin_baptism_review", args=[self.baptism.id]),
            {"action": "complete"},
        )
        self.client.post(reverse("admin_generate_baptism_certificate", args=[self.baptism.id]))

        self.baptism.refresh_from_db()
        self.assertEqual(self.baptism.status, SacramentStatus.SCHEDULED)
        self.assertIsNone(self.baptism.register_number)
        self.assertTrue(self.baptism.certificate_generated)
        self.assertTrue(Certificate.objects.filter(object_id=self.baptism.id).exists())

        response = self.client.get(reverse("admin_baptism_review", args=[self.baptism.id]))
        self.assertContains(response, "not reached yet")
        self.assertContains(response, "no register number")

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_pending_baptism_certificate_can_be_printed_but_not_a_rejected_one(self):
        self._set_status(SacramentStatus.PENDING, None)
        self.client.force_login(self.admin)
        url = reverse("admin_generate_baptism_certificate", args=[self.baptism.id])
        self.client.post(url)
        self.baptism.refresh_from_db()
        self.assertEqual(self.baptism.status, SacramentStatus.PENDING)
        self.assertEqual(Certificate.objects.filter(object_id=self.baptism.id).count(), 1)
        self.assertContains(self.client.get(reverse("admin_baptism_review", args=[self.baptism.id])),
                            "No service date set")

        Certificate.objects.filter(object_id=self.baptism.id).update(is_valid=False)
        self._set_status(SacramentStatus.REJECTED, None)
        self.client.post(url)
        self.assertEqual(Certificate.objects.filter(object_id=self.baptism.id).count(), 1)
        self.assertFalse(Certificate.objects.filter(object_id=self.baptism.id, is_valid=True).exists())

    def test_baptism_on_its_date_can_be_completed(self):
        self._set_status(SacramentStatus.SCHEDULED, timezone.localdate())
        self.client.force_login(self.admin)

        self.client.post(
            reverse("admin_baptism_review", args=[self.baptism.id]),
            {"action": "complete"},
        )

        self.baptism.refresh_from_db()
        self.assertEqual(self.baptism.status, SacramentStatus.COMPLETED)


class BaptismWorkflowTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username="workflow-admin", password="pw", is_staff=True)
        self.client.force_login(self.admin)
        self.officiant = Officiant.objects.create(name="John Doe", title="Pastor")
        self.slot = AvailableSlot.objects.create(
            activity_type=AvailableSlot.ACTIVITY_BAPTISM,
            date=timezone.localdate() + timedelta(days=7),
        )

    def _baptism(self, first_name="Ana", **fields):
        person = Person.objects.create(
            first_name=first_name, last_name="Candidate", gender="Female", date_of_birth=date(1998, 1, 1),
        )
        return Baptism.objects.create(person=person, **fields)

    def _review(self, baptism, **data):
        return self.client.post(reverse("admin_baptism_review", args=[baptism.id]), data)

    def test_approve_requires_preparation(self):
        baptism = self._baptism()
        self._review(baptism, action="approve")
        baptism.refresh_from_db()
        self.assertEqual(baptism.status, SacramentStatus.PENDING)

        self._review(baptism, action="update_details", preparation_completed="on", location="Main hall", witnesses="Eve")
        self._review(baptism, action="approve")
        baptism.refresh_from_db()
        self.assertEqual(baptism.status, SacramentStatus.APPROVED)
        self.assertEqual(baptism.location, "Main hall")

    def test_approved_request_can_be_rejected(self):
        baptism = self._baptism(status=SacramentStatus.APPROVED)
        self._review(baptism, action="reject", admin_comment="Not ready yet")
        baptism.refresh_from_db()
        self.assertEqual(baptism.status, SacramentStatus.REJECTED)

    def test_many_people_can_be_scheduled_on_one_date(self):
        first = self._baptism("Ana", status=SacramentStatus.APPROVED)
        second = self._baptism("Ben", status=SacramentStatus.APPROVED)
        for baptism in (first, second):
            self._review(baptism, action="schedule", available_slot=str(self.slot.id), officiant_id=str(self.officiant.id))
            baptism.refresh_from_db()
            self.assertEqual(baptism.status, SacramentStatus.SCHEDULED)
            self.assertEqual(baptism.officiant_obj, self.officiant)
        self.slot.refresh_from_db()
        self.assertTrue(self.slot.is_available)

    def test_cancelling_does_not_reopen_a_closed_slot(self):
        self.slot.is_available = False
        self.slot.save()
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, available_slot=self.slot)
        self._review(baptism, action="cancel", admin_comment="Moved away")
        self.slot.refresh_from_db()
        self.assertFalse(self.slot.is_available)

    def test_register_number_assigned_on_completion(self):
        today = timezone.localdate()
        first = self._baptism("Ana", status=SacramentStatus.SCHEDULED, baptism_date=today)
        second = self._baptism("Ben", status=SacramentStatus.SCHEDULED, baptism_date=today)
        self.assertIsNone(first.register_number)
        self._review(first, action="complete")
        self._review(second, action="complete")
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.register_number, f"BAP-{today.year}-0001")
        self.assertEqual(second.register_number, f"BAP-{today.year}-0002")

    def test_actions_are_recorded_in_history(self):
        baptism = self._baptism(status=SacramentStatus.APPROVED)
        self._review(baptism, action="reject", admin_comment="First note")
        entry = BaptismStatusHistory.objects.get(baptism=baptism)
        self.assertEqual(entry.action, "reject")
        self.assertEqual(entry.from_status, SacramentStatus.APPROVED)
        self.assertEqual(entry.to_status, SacramentStatus.REJECTED)
        self.assertEqual(entry.comment, "First note")
        self.assertEqual(entry.actor, self.admin)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_regenerating_a_revoked_certificate_issues_a_new_number(self):
        baptism = self._baptism(status=SacramentStatus.COMPLETED, baptism_date=timezone.localdate())
        url = reverse("admin_generate_baptism_certificate", args=[baptism.id])
        self.client.post(url)
        original = Certificate.objects.get(object_id=baptism.id)
        original.is_valid = False
        original.save()

        self.client.post(url)

        certificates = Certificate.objects.filter(object_id=baptism.id)
        self.assertEqual(certificates.count(), 2)
        replacement = certificates.get(is_valid=True)
        self.assertNotEqual(replacement.certificate_number, original.certificate_number)

    def test_blackout_closes_open_slots_and_warns_about_bookings(self):
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, available_slot=self.slot)
        response = self.client.post(
            reverse("admin_scheduling"),
            {"action": "add_blackout", "date": self.slot.date.isoformat(), "activity_type": "All", "reason": "Conference"},
            follow=True,
        )
        self.slot.refresh_from_db()
        self.assertFalse(self.slot.is_available)
        self.assertContains(response, "already scheduled")
        baptism.refresh_from_db()
        self.assertEqual(baptism.status, SacramentStatus.SCHEDULED)

    def test_review_page_renders_details_and_history(self):
        baptism = self._baptism(status=SacramentStatus.APPROVED, location="River side", witnesses="Eve\nTom")
        self._review(baptism, action="reject", admin_comment="Needs more classes")
        response = self.client.get(reverse("admin_baptism_review", args=[baptism.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "River side")
        self.assertContains(response, "Needs more classes")
        self.assertContains(response, "Approved &rarr; Rejected")

    def test_member_request_has_no_date_and_ignores_a_posted_slot(self):
        person = Person.objects.create(first_name="Mia", last_name="Member", gender="Female", date_of_birth=date(2000, 1, 1))
        member = User.objects.create_user(username="mia", password="pw")
        MemberAccount.objects.create(user=member, person=person)
        self.client.force_login(member)

        page = self.client.get(reverse("member_baptism_request"))
        self.assertNotContains(page, 'name="available_slot"')

        self.client.post(reverse("member_baptism_request"), {"available_slot": str(self.slot.id)})
        baptism = Baptism.objects.get(person=person)
        self.assertEqual(baptism.status, SacramentStatus.PENDING)
        self.assertIsNone(baptism.available_slot)
        self.assertIsNone(baptism.baptism_date)

    def _drawn_text(self, action):
        """Run `action` and return every centred string drawn on certificate pages."""
        from unittest import mock

        from reportlab.pdfgen.canvas import Canvas

        drawn = []
        original = Canvas.drawCentredString

        def spy(canvas, x, y, text, *args, **kwargs):
            drawn.append(str(text))
            return original(canvas, x, y, text, *args, **kwargs)

        with mock.patch.object(Canvas, "drawCentredString", spy):
            action()
        return drawn

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_certificate_prints_officiant_witness_and_register_number(self):
        baptism = self._baptism(
            status=SacramentStatus.SCHEDULED,
            baptism_date=timezone.localdate(),
            witnesses="\nEric Mugisha\nGrace Ineza",
            officiant_obj=self.officiant,
            officiant=str(self.officiant),
        )
        drawn = self._drawn_text(
            lambda: self.client.post(reverse("admin_generate_baptism_certificate", args=[baptism.id]))
        )
        baptism.refresh_from_db()
        self.assertEqual(baptism.status, SacramentStatus.COMPLETED)
        self.assertTrue(baptism.register_number)
        self.assertIn("Pastor John Doe", drawn)
        self.assertIn("Eric Mugisha", drawn)
        self.assertTrue(any(f"Register No. {baptism.register_number}" in text for text in drawn))

    def test_preview_renders_without_officiant_witness_or_register_number(self):
        from base.services.certificates import render_baptism_preview_pdf

        baptism = self._baptism(status=SacramentStatus.APPROVED)
        drawn = self._drawn_text(lambda: render_baptism_preview_pdf(baptism, "baptism_og"))
        self.assertFalse(any("Register No." in text for text in drawn))
        footer = [text for text in drawn if text.startswith("Issued ")]
        self.assertEqual(len(footer), 1)


class WeddingWorkflowTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username="wedding-admin", password="pw", is_staff=True)
        self.client.force_login(self.admin)
        self.officiant = Officiant.objects.create(name="Paul Officiant", title="Pastor")
        self.today = timezone.localdate()
        self.slot = self._slot(days=30, hour=12)
        self.groom = self._person("Gabriel", "Male", date(1995, 1, 1), member=True)
        self.bride = self._person("Bella", "Female", date(1996, 1, 1), member=True)

    def _slot(self, days, hour):
        from datetime import time as dtime

        return AvailableSlot.objects.create(
            activity_type=AvailableSlot.ACTIVITY_WEDDING,
            date=self.today + timedelta(days=days),
            time=dtime(hour, 0),
        )

    def _person(self, first, gender, dob, member=False):
        return Person.objects.create(first_name=first, last_name="Test", gender=gender, date_of_birth=dob, is_member=member)

    def _wedding(self, groom=None, bride=None, **fields):
        fields.setdefault("status", SacramentStatus.APPROVED)
        return Wedding.objects.create(groom=groom or self.groom, bride=bride or self.bride, **fields)

    def _review(self, wedding, **data):
        return self.client.post(reverse("admin_wedding_review", args=[wedding.id]), data, follow=True)

    def _married_wedding(self, groom=None, bride=None):
        wedding = self._wedding(
            groom, bride, status=SacramentStatus.SCHEDULED, wedding_date=self.today,
            civil_marriage_date=self.today, civil_marriage_certificate="civil_marriage_certificates/civ-1.pdf",
            counselling_completed=True,
        )
        self._review(wedding, action="mark_married")
        wedding.refresh_from_db()
        return wedding

    # --- married status ---------------------------------------------------

    def test_marking_married_records_both_people_and_a_register_number(self):
        wedding = self._married_wedding()
        self.assertEqual(wedding.status, SacramentStatus.MARRIED)
        self.assertEqual(wedding.register_number, f"MAR-{self.today.year}-0001")
        for person, spouse in ((self.groom, self.bride), (self.bride, self.groom)):
            person.refresh_from_db()
            self.assertEqual(person.marital_status, "Married")
            self.assertEqual(person.spouse_name, str(spouse))

    def test_mark_married_requires_date_civil_marriage_and_counselling(self):
        wedding = self._wedding(status=SacramentStatus.SCHEDULED, wedding_date=self.today + timedelta(days=3))
        response = self._review(wedding, action="mark_married")
        wedding.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.SCHEDULED)
        self.assertContains(response, "wedding date has not been reached")
        self.assertContains(response, "civil marriage")
        self.assertContains(response, "counselling")

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_certificate_keeps_the_couple_married(self):
        wedding = self._married_wedding()
        self.client.post(reverse("admin_generate_wedding_certificate", args=[wedding.id]))
        wedding.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.MARRIED)
        self.assertTrue(wedding.certificate_generated)
        other_bride = self._person("Other", "Female", date(1997, 1, 1))
        new_wedding = self._wedding(groom=self.groom, bride=other_bride)
        self._review(new_wedding, action="schedule", available_slot=str(self.slot.id), officiant_id=str(self.officiant.id))
        new_wedding.refresh_from_db()
        self.assertEqual(new_wedding.status, SacramentStatus.APPROVED)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_certificate_can_be_printed_before_the_marriage_is_recorded(self):
        wedding = self._wedding(status=SacramentStatus.SCHEDULED, wedding_date=self.today + timedelta(days=5))
        self.client.post(reverse("admin_generate_wedding_certificate", args=[wedding.id]))
        self.assertTrue(Certificate.objects.filter(object_id=wedding.id, is_valid=True).exists())
        wedding.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.SCHEDULED)
        response = self.client.get(reverse("admin_wedding_review", args=[wedding.id]))
        self.assertContains(response, "Civil marriage (date and certificate) not recorded")
        self.assertContains(response, "Counselling not signed off")
        self.assertContains(response, "Not marked as married yet")

    def test_no_certificate_for_a_cancelled_wedding(self):
        wedding = self._wedding(status=SacramentStatus.CANCELLED, wedding_date=self.today)
        self.client.post(reverse("admin_generate_wedding_certificate", args=[wedding.id]))
        self.assertFalse(Certificate.objects.filter(object_id=wedding.id).exists())

    def test_divorce_requires_a_reason_and_frees_both_people(self):
        wedding = self._married_wedding()
        self._review(wedding, action="mark_divorced", admin_comment="")
        wedding.refresh_from_db()
        self.assertEqual(wedding.marriage_resolution, "")

        self._review(wedding, action="mark_divorced", admin_comment="Court case 123")
        wedding.refresh_from_db()
        self.assertEqual(wedding.marriage_resolution, Wedding.RESOLUTION_DIVORCED)
        self.assertEqual(wedding.resolution_date, self.today)
        self.groom.refresh_from_db()
        self.assertEqual(self.groom.marital_status, "Divorced")

        other_bride = self._person("Other", "Female", date(1997, 1, 1))
        new_wedding = self._wedding(groom=self.groom, bride=other_bride)
        self._review(new_wedding, action="schedule", available_slot=str(self.slot.id), officiant_id=str(self.officiant.id))
        new_wedding.refresh_from_db()
        self.assertEqual(new_wedding.status, SacramentStatus.SCHEDULED)

    def test_civil_marriage_to_the_same_partner_does_not_block(self):
        for person, spouse in ((self.groom, self.bride), (self.bride, self.groom)):
            person.marital_status = "Married"
            person.spouse_name = str(spouse)
            person.save()
        wedding = self._wedding()
        self._review(wedding, action="schedule", available_slot=str(self.slot.id), officiant_id=str(self.officiant.id))
        wedding.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.SCHEDULED)

    # --- scheduling -------------------------------------------------------

    def test_schedule_books_the_slot_and_keeps_the_chosen_date(self):
        old_slot = self._slot(days=10, hour=14)
        wedding = self._wedding()
        self._review(wedding, action="schedule", available_slot=str(old_slot.id), officiant_id=str(self.officiant.id))
        self._review(wedding, action="schedule", available_slot=str(self.slot.id), officiant_id=str(self.officiant.id))
        wedding.refresh_from_db()
        old_slot.refresh_from_db()
        self.slot.refresh_from_db()
        self.assertEqual(wedding.wedding_date, self.slot.date)
        self.assertEqual(wedding.wedding_time, self.slot.time)
        self.assertEqual(wedding.officiant_obj, self.officiant)
        self.assertFalse(self.slot.is_available)
        self.assertTrue(old_slot.is_available)

    def test_a_slot_cannot_be_booked_by_two_weddings(self):
        first = self._wedding()
        self._review(first, action="schedule", available_slot=str(self.slot.id), officiant_id=str(self.officiant.id))
        second = self._wedding(
            groom=self._person("Sam", "Male", date(1990, 1, 1)), bride=self._person("Sara", "Female", date(1990, 1, 1)),
        )
        self._review(second, action="schedule", available_slot=str(self.slot.id), officiant_id=str(self.officiant.id))
        second.refresh_from_db()
        self.assertEqual(second.status, SacramentStatus.APPROVED)

    def test_cancel_releases_the_slot_and_closes_the_request(self):
        wrequest = WeddingRequest.objects.create(submitter=self.groom, partner=self.bride, submitter_role="groom", status=SacramentStatus.APPROVED)
        wedding = self._wedding(wedding_request=wrequest)
        self._review(wedding, action="schedule", available_slot=str(self.slot.id), officiant_id=str(self.officiant.id))
        self._review(wedding, action="cancel", admin_comment="Couple postponed")
        wedding.refresh_from_db()
        wrequest.refresh_from_db()
        self.slot.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.CANCELLED)
        self.assertEqual(wrequest.status, SacramentStatus.CANCELLED)
        self.assertTrue(self.slot.is_available)

    def test_married_wedding_cannot_be_cancelled(self):
        wedding = self._married_wedding()
        self.client.post(reverse("admin_wedding_cancel", args=[wedding.id]), {"admin_comment": "x"})
        wedding.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.MARRIED)

    # --- requests ---------------------------------------------------------

    def test_request_is_approved_once_and_linked(self):
        wrequest = WeddingRequest.objects.create(
            submitter=self.groom, partner=self.bride, submitter_role="groom", available_slot=self.slot,
            partner_is_member=True,
        )
        url = reverse("admin_wedding_request_review", args=[wrequest.id])
        self.client.post(url, {"action": "approve"})
        self.client.post(url, {"action": "approve"})
        weddings = Wedding.objects.filter(groom=self.groom, bride=self.bride)
        self.assertEqual(weddings.count(), 1)
        wedding = weddings.get()
        self.assertEqual(wedding.wedding_request, wrequest)
        self.assertEqual(wedding.wedding_date, self.slot.date)
        self.slot.refresh_from_db()
        self.assertFalse(self.slot.is_available)

    def test_approval_checks_gender(self):
        wrequest = WeddingRequest.objects.create(
            submitter=self.groom, partner=self._person("Pat", "Male", date(1995, 1, 1), member=True),
            submitter_role="groom", partner_is_member=True,
        )
        self.client.post(reverse("admin_wedding_request_review", args=[wrequest.id]), {"action": "approve"})
        self.assertFalse(Wedding.objects.filter(wedding_request=wrequest).exists())

    def _member_login(self, person):
        user = User.objects.create_user(username=f"member-{person.first_name.lower()}", password="pw")
        MemberAccount.objects.create(user=user, person=person)
        self.client.force_login(user)

    def _non_member_partner_post(self, **overrides):
        data = {
            "owner_role": "groom", "has_read": "on", "available_slot": str(self.slot.id),
            "partner_first_name": "Nadia", "partner_last_name": "Outsider", "partner_gender": "Female",
            "partner_date_of_birth": "1996-05-05", "partner_church_name": "Other Church",
            "partner_province": "Kigali", "partner_district": "Gasabo", "partner_sector": "Remera",
            "partner_cell": "Rukiri", "partner_village": "Amahoro",
        }
        data.update(overrides)
        return data

    def test_member_under_21_cannot_request(self):
        young = self._person("Young", "Male", self.today.replace(year=self.today.year - 19), member=True)
        self._member_login(young)
        self.client.post(reverse("member_wedding_request"), self._non_member_partner_post())
        self.assertFalse(WeddingRequest.objects.filter(submitter=young).exists())
        self.assertFalse(Person.objects.filter(first_name="Nadia").exists())

    def test_invalid_slot_leaves_no_orphan_partner(self):
        self._member_login(self.groom)
        self.client.post(reverse("member_wedding_request"), self._non_member_partner_post(available_slot="not-a-slot"))
        self.assertFalse(Person.objects.filter(first_name="Nadia").exists())

    def test_known_non_member_partner_is_reused(self):
        existing = Person.objects.create(first_name="Nadia", last_name="Outsider", gender="Female", date_of_birth=date(1996, 5, 5))
        self._member_login(self.groom)
        self.client.post(reverse("member_wedding_request"), self._non_member_partner_post())
        wrequest = WeddingRequest.objects.get(submitter=self.groom)
        self.assertEqual(wrequest.partner, existing)
        self.assertEqual(Person.objects.filter(first_name="Nadia").count(), 1)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_review_page_renders(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        wedding = self._wedding(witnesses="Eric\nGrace")
        self._review(wedding, action="update_details", witnesses="Eric\nGrace", civil_marriage_date=self.today.isoformat(),
                     civil_marriage_certificate=SimpleUploadedFile("civil.pdf", b"%PDF-1.4", content_type="application/pdf"))
        wedding.refresh_from_db()
        self.assertTrue(wedding.civil_marriage_recorded)
        response = self.client.get(reverse("admin_wedding_review", args=[wedding.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, wedding.civil_marriage_certificate.url)
        self.assertContains(response, "Update details")

        # Saving again without a file keeps the uploaded certificate.
        self._review(wedding, action="update_details", witnesses="Eric", civil_marriage_date=self.today.isoformat())
        wedding.refresh_from_db()
        self.assertTrue(wedding.civil_marriage_certificate)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_civil_marriage_needs_a_date_and_a_valid_certificate_file(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        wedding = self._wedding(status=SacramentStatus.SCHEDULED, wedding_date=self.today, counselling_completed=True)
        response = self._review(wedding, action="update_details", civil_marriage_date=self.today.isoformat(),
                                civil_marriage_certificate=SimpleUploadedFile("civil.txt", b"x", content_type="text/plain"))
        self.assertContains(response, "must be PDF, PNG, or JPG")
        wedding.refresh_from_db()
        self.assertFalse(wedding.civil_marriage_certificate)
        self.assertIsNone(wedding.civil_marriage_date)

        # A date alone does not record the civil marriage.
        self._review(wedding, action="update_details", civil_marriage_date=self.today.isoformat())
        wedding.refresh_from_db()
        self.assertFalse(wedding.civil_marriage_recorded)
        response = self._review(wedding, action="mark_married")
        self.assertContains(response, "civil marriage (date and certificate) is not recorded")
        wedding.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.SCHEDULED)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_certificate_prints_officiant_witnesses_and_register_number(self):
        from unittest import mock

        from reportlab.pdfgen.canvas import Canvas

        wedding = self._married_wedding()
        wedding.officiant_obj = self.officiant
        wedding.witnesses = "Jean Bosco\nAlice Uwera"
        wedding.save()
        drawn = []
        original = Canvas.drawCentredString

        def spy(canvas, x, y, text, *args, **kwargs):
            drawn.append(str(text))
            return original(canvas, x, y, text, *args, **kwargs)

        with mock.patch.object(Canvas, "drawCentredString", spy):
            self.client.post(reverse("admin_generate_wedding_certificate", args=[wedding.id]))
        self.assertIn("Pastor Paul Officiant", drawn)
        self.assertIn("Jean Bosco", drawn)
        self.assertIn("Alice Uwera", drawn)
        self.assertTrue(any(f"Register No. {wedding.register_number}" in text for text in drawn))


class DeletionReviewTests(TestCase):
    """Every delete goes through the review page; only superusers can confirm."""

    def setUp(self):
        from datetime import time as dtime

        self.staff = User.objects.create_user(username="del-staff", password="pw", is_staff=True)
        self.superuser = User.objects.create_superuser(username="del-super", password="pw")
        self.client.force_login(self.superuser)
        self.groom = Person.objects.create(first_name="Esi", last_name="Test", gender="Male", date_of_birth=date(1990, 1, 1), is_member=True)
        self.bride = Person.objects.create(first_name="Eliana", last_name="Test", gender="Female", date_of_birth=date(1991, 1, 1))
        self.slot = AvailableSlot.objects.create(
            activity_type=AvailableSlot.ACTIVITY_WEDDING,
            date=timezone.localdate() + timedelta(days=20), time=dtime(12, 0), is_available=False,
        )
        self.wedding = Wedding.objects.create(
            groom=self.groom, bride=self.bride, status=SacramentStatus.CANCELLED, available_slot=self.slot,
        )

    def _review_url(self, kind="wedding", obj=None):
        return reverse("admin_delete_review", args=[kind, (obj or self.wedding).id])

    def _delete(self, kind="wedding", obj=None, reason="Entered in error"):
        return self.client.post(
            self._review_url(kind, obj), {"action": "delete", "reason": reason}, follow=True,
        )

    def _certificate(self, valid=True):
        return Certificate.objects.create(
            certificate_number="CHR-DEL-1", service_type=Certificate.WEDDING,
            content_type=ContentType.objects.get_for_model(Wedding), object_id=self.wedding.id,
            design_template="wedding_og", is_valid=valid,
        )

    def test_old_delete_endpoint_opens_the_review_page(self):
        response = self.client.post(reverse("admin_wedding_delete", args=[self.wedding.id]))
        self.assertRedirects(response, self._review_url())
        self.assertTrue(Wedding.objects.filter(id=self.wedding.id).exists())

    def test_valid_certificate_blocks_the_delete_and_links_to_revoke(self):
        self._certificate()
        response = self.client.get(self._review_url())
        self.assertContains(response, "CHR-DEL-1")
        self.assertContains(response, reverse("admin_certificate_list") + "?q=CHR-DEL-1")
        self.assertFalse(response.context["report"].can_delete)

        self._delete()
        self.assertTrue(Wedding.objects.filter(id=self.wedding.id).exists())

    def test_open_wedding_can_be_deleted_as_a_mistake(self):
        self.wedding.status = SacramentStatus.APPROVED
        self.wedding.save()
        report = self.client.get(self._review_url()).context["report"]
        self.assertTrue(report.can_delete)
        self._delete()
        self.assertFalse(Wedding.objects.filter(id=self.wedding.id).exists())

    def test_staff_delete_when_nothing_blocks_but_cannot_override(self):
        self.client.force_login(self.staff)
        response = self.client.get(self._review_url())
        self.assertTrue(response.context["can_confirm"])
        self.assertFalse(response.context["can_override"])
        self._delete()
        self.assertFalse(Wedding.objects.filter(id=self.wedding.id).exists())

    def test_delete_needs_a_reason(self):
        self._delete(reason="")
        self._delete(reason="no")
        self.assertNotContains(self.client.get(self._review_url()), "to confirm")
        self.assertTrue(Wedding.objects.filter(id=self.wedding.id).exists())
        self.assertFalse(DeletedRecord.objects.exists())

    def test_delete_keeps_a_snapshot_frees_the_slot_and_keeps_revoked_certificate(self):
        certificate = self._certificate(valid=False)
        wedding_id = self.wedding.id
        self._delete()

        self.assertFalse(Wedding.objects.filter(id=wedding_id).exists())
        record = DeletedRecord.objects.get()
        self.assertEqual(record.record_id, str(wedding_id))
        self.assertEqual(record.reason, "Entered in error")
        self.assertEqual(record.deleted_by, self.superuser)
        self.assertEqual(str(record.snapshot["fields"]["groom"]), str(self.groom.id))
        self.slot.refresh_from_db()
        self.assertTrue(self.slot.is_available)
        self.assertTrue(Person.objects.filter(id=self.groom.id).exists())

        self.assertTrue(Certificate.objects.filter(id=certificate.id).exists())
        response = self.client.get(reverse("verify_certificate", args=[certificate.certificate_number]))
        self.assertContains(response, "has been removed from the register")

        listing = self.client.get(reverse("admin_deleted_records"))
        self.assertContains(listing, "Entered in error")

    def test_person_named_in_a_sacrament_cannot_be_deleted_but_can_be_deactivated(self):
        self.client.force_login(self.staff)
        response = self.client.get(self._review_url("member", self.groom))
        self.assertFalse(response.context["report"].can_delete)

        self.client.post(self._review_url("member", self.groom), {"action": "deactivate"})
        self.groom.refresh_from_db()
        self.assertFalse(self.groom.is_active)

    def test_person_with_no_records_can_be_deleted_with_their_login(self):
        person = Person.objects.create(first_name="Solo", last_name="Test", gender="Male", date_of_birth=date(1990, 1, 1), is_member=True)
        user = User.objects.create_user(username="solo", password="pw")
        MemberAccount.objects.create(user=user, person=person)
        self._delete("member", person)
        self.assertFalse(Person.objects.filter(id=person.id).exists())
        self.assertFalse(User.objects.filter(id=user.id).exists())
        self.assertEqual(DeletedRecord.objects.get().record_type, "Member")


class DedicationWorkflowTests(TestCase):
    """Baby dedication: church-set dates, single parents with a reason, children aged 5 or under."""

    def setUp(self):
        from datetime import time as dtime

        self.today = timezone.localdate()
        self.admin = User.objects.create_user(username="ded-admin", password="pw", is_staff=True)
        self.officiant = Officiant.objects.create(name="Paul Officiant", title="Pastor")
        self.father = Person.objects.create(first_name="John", last_name="Parent", gender="Male",
                                            date_of_birth=date(1990, 1, 1), is_member=True)
        self.mother = Person.objects.create(first_name="Mary", last_name="Parent", gender="Female",
                                            date_of_birth=date(1992, 1, 1), is_member=True)
        self.member_user = User.objects.create_user(username="john", password="pw")
        MemberAccount.objects.create(user=self.member_user, person=self.father)
        self.mother_user = User.objects.create_user(username="mary", password="pw")
        MemberAccount.objects.create(user=self.mother_user, person=self.mother)
        self.slot = AvailableSlot.objects.create(
            activity_type=AvailableSlot.ACTIVITY_DEDICATION, date=self.today + timedelta(days=14), time=dtime(10, 0),
        )

    def _child(self, years_old=1, first="Baby"):
        dob = self.today.replace(year=self.today.year - years_old) - timedelta(days=10)
        return Person.objects.create(first_name=first, last_name="Parent", gender="Female",
                                     date_of_birth=dob, is_child_profile=True)

    def _dedication(self, **fields):
        fields.setdefault("child", self._child())
        fields.setdefault("father", self.father)
        fields.setdefault("mother", self.mother)
        fields.setdefault("scripture_reference", "Proverbs 22:6")
        fields.setdefault("scripture_text", "Train up a child in the way he should go.")
        return BabyDedication.objects.create(**fields)

    def _request(self, **overrides):
        data = {
            "my_role": "father", "child_mode": "new",
            "child_first_name": "Grace", "child_last_name": "Parent", "child_gender": "Female",
            "child_date_of_birth": (self.today - timedelta(days=200)).isoformat(),
            "other_parent_mode": "member", "other_member_id": str(self.mother.id),
            "scripture_reference": "Proverbs 22:6", "scripture_text": "Train up a child.",
        }
        data.update(overrides)
        self.client.force_login(self.member_user)
        return self.client.post(reverse("member_dedication_request"), data)

    def _review(self, dedication, **data):
        self.client.force_login(self.admin)
        response = self.client.post(reverse("admin_dedication_review", args=[dedication.id]), data)
        dedication.refresh_from_db()
        return response

    # --- member request --------------------------------------------------------

    def test_request_links_both_member_parents_and_has_no_date(self):
        self._request()
        dedication = BabyDedication.objects.get()
        self.assertEqual(dedication.father, self.father)
        self.assertEqual(dedication.mother, self.mother)
        self.assertIsNone(dedication.dedication_date)
        self.assertIsNone(dedication.available_slot)
        self.assertEqual(dedication.history.get().action, "submit")
        # The other parent sees it too.
        self.client.force_login(self.mother_user)
        self.assertEqual(self.client.get(reverse("member_dedication_status", args=[dedication.id])).status_code, 200)

    def test_child_older_than_five_is_refused(self):
        old_dob = self.today.replace(year=self.today.year - 6)
        self._request(child_date_of_birth=old_dob.isoformat())
        self.assertFalse(BabyDedication.objects.exists())

    def test_single_parent_needs_a_reason(self):
        self._request(other_parent_mode="none", single_parent_reason="")
        self.assertFalse(BabyDedication.objects.exists())
        self._request(other_parent_mode="none", single_parent_reason="Mother deceased")
        dedication = BabyDedication.objects.get()
        self.assertIsNone(dedication.mother)
        self.assertEqual(dedication.single_parent_reason, "Mother deceased")

    def test_non_member_parent_is_stored_once_with_real_details(self):
        details = {"other_parent_mode": "non_member", "other_first_name": "Ana", "other_last_name": "Outside",
                   "other_date_of_birth": "1993-03-03", "other_phone": "0788555111"}
        self._request(**details)
        mother = BabyDedication.objects.get().mother
        self.assertEqual((mother.gender, mother.date_of_birth), ("Female", date(1993, 3, 3)))
        self.assertFalse(mother.is_member)
        # A second child with the same mother reuses her record.
        self._request(child_first_name="Second", **details)
        self.assertEqual(Person.objects.filter(first_name="Ana", last_name="Outside").count(), 1)

    def test_non_member_parent_needs_a_phone(self):
        self._request(other_parent_mode="non_member", other_first_name="Ana", other_last_name="Outside",
                      other_date_of_birth="1993-03-03", other_phone="")
        self.assertFalse(BabyDedication.objects.exists())
        self.assertFalse(Person.objects.filter(first_name="Ana").exists())

    def test_same_child_cannot_be_requested_twice(self):
        self._request()
        self._request()
        self.assertEqual(BabyDedication.objects.count(), 1)
        self.assertEqual(Person.objects.filter(first_name="Grace", is_child_profile=True).count(), 1)

    def test_member_can_cancel_and_resubmit_after_rejection(self):
        dedication = self._dedication()
        self._review(dedication, action="reject", admin_comment="Please correct the date of birth.")
        self.assertEqual(dedication.status, SacramentStatus.REJECTED)

        self.client.force_login(self.member_user)
        new_dob = self.today - timedelta(days=100)
        self.client.post(reverse("member_dedication_edit", args=[dedication.id]), {
            "my_role": "father", "child_first_name": "Baby", "child_last_name": "Parent", "child_gender": "Female",
            "child_date_of_birth": new_dob.isoformat(), "other_parent_mode": "member",
            "other_member_id": str(self.mother.id), "scripture_reference": "Psalm 127:3", "scripture_text": "Children are a heritage.",
        })
        dedication.refresh_from_db()
        self.assertEqual(dedication.status, SacramentStatus.PENDING)
        self.assertEqual(dedication.child.date_of_birth, new_dob)
        self.assertEqual(dedication.scripture_reference, "Psalm 127:3")

        self.client.post(reverse("member_dedication_cancel", args=[dedication.id]), {"reason": "Moving away"})
        dedication.refresh_from_db()
        self.assertEqual(dedication.status, SacramentStatus.CANCELLED)

    # --- admin workflow ----------------------------------------------------------

    def test_church_schedules_on_its_date_and_the_date_sticks(self):
        dedication = self._dedication(status=SacramentStatus.APPROVED)
        self._review(dedication, action="schedule", available_slot=str(self.slot.id), officiant_id=str(self.officiant.id))
        self.assertEqual(dedication.status, SacramentStatus.SCHEDULED)
        self.assertEqual(dedication.dedication_date, self.slot.date)
        self.assertEqual(dedication.officiant_obj, self.officiant)
        dedication.save()
        dedication.refresh_from_db()
        self.assertEqual(dedication.dedication_date, self.slot.date)
        self.slot.refresh_from_db()
        self.assertTrue(self.slot.is_available)  # Shared date: other families can use it too.

    def test_schedule_refused_when_child_would_be_over_five(self):
        child = self._child(years_old=5)
        # Five today, six the day before the dedication date.
        child.date_of_birth = self.slot.date.replace(year=self.slot.date.year - 6) - timedelta(days=1)
        child.save()
        dedication = self._dedication(child=child, status=SacramentStatus.APPROVED)
        self._review(dedication, action="schedule", available_slot=str(self.slot.id), officiant_id=str(self.officiant.id))
        self.assertEqual(dedication.status, SacramentStatus.APPROVED)

    def test_complete_only_on_or_after_the_date_and_gets_a_register_number(self):
        dedication = self._dedication(status=SacramentStatus.SCHEDULED, dedication_date=self.today + timedelta(days=3))
        self._review(dedication, action="complete")
        self.assertEqual(dedication.status, SacramentStatus.SCHEDULED)

        dedication.dedication_date = self.today
        dedication.save()
        self._review(dedication, action="complete")
        self.assertEqual(dedication.status, SacramentStatus.COMPLETED)
        self.assertEqual(dedication.register_number, f"DED-{self.today.year}-0001")

    def test_certificate_can_be_printed_any_time_and_does_not_change_the_status(self):
        dedication = self._dedication(status=SacramentStatus.SCHEDULED, dedication_date=self.today)
        self.client.force_login(self.admin)
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            self.client.post(reverse("admin_generate_dedication_certificate", args=[dedication.id]))
            self.assertEqual(Certificate.objects.count(), 1)
            dedication.refresh_from_db()
            self.assertEqual(dedication.status, SacramentStatus.SCHEDULED)
            self.assertContains(self.client.get(reverse("admin_dedication_review", args=[dedication.id])),
                                "Not marked completed yet")
            self._review(dedication, action="complete")
            self.client.post(reverse("admin_generate_dedication_certificate", args=[dedication.id]))
        self.assertEqual(Certificate.objects.count(), 1)  # the same certificate, regenerated
        dedication.refresh_from_db()
        self.assertEqual(dedication.status, SacramentStatus.COMPLETED)

    def test_single_parent_certificate_names_only_that_parent(self):
        from unittest import mock
        from reportlab.pdfgen.canvas import Canvas

        dedication = self._dedication(status=SacramentStatus.COMPLETED, dedication_date=self.today, mother=None,
                                      single_parent_reason="Father raises the child alone", officiant_obj=self.officiant)
        drawn = []
        original = Canvas.drawString

        def spy(canvas, x, y, text, *args, **kwargs):
            drawn.append(text)
            return original(canvas, x, y, text, *args, **kwargs)

        self.client.force_login(self.admin)
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()), mock.patch.object(Canvas, "drawString", spy):
            self.client.post(reverse("admin_generate_dedication_certificate", args=[dedication.id]))
        self.assertTrue(any("Father:" in t and "John Parent" in t for t in drawn))
        self.assertFalse(any("Mother:" in t for t in drawn))
        self.assertIn("Pastor Paul Officiant", drawn)

    def test_family_edit_checks_gender_and_single_parent_reason(self):
        dedication = self._dedication()
        self._review(dedication, action="update_family", father_id="", mother_id=str(self.mother.id), single_parent_reason="")
        self.assertEqual(dedication.father, self.father)
        self._review(dedication, action="update_family", father_id="", mother_id=str(self.mother.id),
                     single_parent_reason="Father deceased")
        self.assertIsNone(dedication.father)
        self.assertEqual(dedication.history.first().action, "update_family")

    def test_admin_note_edit_does_not_wipe_rejection_reason(self):
        dedication = self._dedication()
        self._review(dedication, action="reject", admin_comment="Missing details")
        self._review(dedication, action="update_request", request_date=self.today.isoformat(),
                     scripture_reference="John 3:16", scripture_text="For God so loved the world.")
        self.assertEqual(dedication.admin_comment, "Missing details")

    def test_walk_in_registration_by_admin(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("admin_dedication_create"), {
            "child_mode": "new", "child_first_name": "Walk", "child_last_name": "In", "child_gender": "Male",
            "child_date_of_birth": (self.today - timedelta(days=60)).isoformat(),
            "father_id": "", "mother_id": str(self.mother.id), "single_parent_reason": "Single mother",
            "scripture_reference": "Psalm 23:1", "scripture_text": "The Lord is my shepherd.",
        })
        dedication = BabyDedication.objects.get()
        self.assertEqual(dedication.status, SacramentStatus.PENDING)
        self.assertIsNone(dedication.father)
        self.assertEqual(dedication.history.get().action, "create")


class PastorPortalTests(TestCase):
    """Pastor accounts: own schedule, availability, declining, pastoral tasks and pre-marital counselling."""

    def setUp(self):
        from datetime import time as dtime

        self.today = timezone.localdate()
        self.admin = User.objects.create_user(username="staff", password="pw", is_staff=True)
        self.pastor_user = User.objects.create_user(username="pastor", password="pw")
        self.pastor = Officiant.objects.create(name="Regis Ntwari", title="Pastor", user=self.pastor_user)
        self.other = Officiant.objects.create(name="Other Pastor", title="Pastor")
        self.groom = Person.objects.create(first_name="Gabriel", last_name="Couple", gender="Male",
                                           date_of_birth=date(1995, 1, 1), is_member=True)
        self.bride = Person.objects.create(first_name="Bella", last_name="Couple", gender="Female",
                                           date_of_birth=date(1996, 1, 1), is_member=True)
        self.day = self.today + timedelta(days=20)
        self.noon = dtime(12, 0)
        self.wedding_slot = AvailableSlot.objects.create(
            activity_type=AvailableSlot.ACTIVITY_WEDDING, date=self.day, time=self.noon,
        )

    # --- helpers ---------------------------------------------------------------

    def _as_pastor(self):
        self.client.force_login(self.pastor_user)

    def _as_staff(self):
        self.client.force_login(self.admin)

    def _baptism(self, first="Ana", **fields):
        person = Person.objects.create(first_name=first, last_name="Candidate", gender="Female",
                                       date_of_birth=date(1998, 1, 1))
        return Baptism.objects.create(person=person, **fields)

    def _wedding(self, **fields):
        fields.setdefault("status", SacramentStatus.APPROVED)
        return Wedding.objects.create(groom=self.groom, bride=self.bride, **fields)

    def _counselled_wedding(self, **fields):
        fields.setdefault("status", SacramentStatus.SCHEDULED)
        fields.setdefault("wedding_date", self.day)
        fields.setdefault("officiant_obj", self.pastor)
        fields.setdefault("counselling_pastor", self.pastor)
        return self._wedding(**fields)

    def _couple(self, wedding, **data):
        self._as_pastor()
        return self.client.post(reverse("pastor_counselling_couple", args=[wedding.id]), data, follow=True)

    # --- access ------------------------------------------------------------------

    def test_login_sends_a_pastor_to_the_pastor_portal(self):
        response = self.client.post(reverse("login"), {"username": "pastor", "password": "pw"})
        self.assertRedirects(response, reverse("pastor_dashboard"), fetch_redirect_response=False)

    def test_pastor_cannot_open_staff_pages_and_others_cannot_open_the_pastor_portal(self):
        self._as_pastor()
        self.assertNotEqual(self.client.get(reverse("admin_dashboard")).status_code, 200)
        member_page = self.client.get(reverse("member_dashboard"))
        self.assertRedirects(member_page, reverse("pastor_dashboard"), fetch_redirect_response=False)
        for name in ("pastor_dashboard", "pastor_schedule", "pastor_availability",
                     "pastor_counselling", "pastor_notifications", "pastor_account"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self._as_staff()
        self.assertNotEqual(self.client.get(reverse("pastor_dashboard")).status_code, 200)

    def test_disabled_login_loses_access(self):
        self.pastor_user.is_active = False
        self.pastor_user.save()
        response = self.client.post(reverse("login"), {"username": "pastor", "password": "pw"})
        self.assertNotEqual(response.status_code, 302)

    def test_staff_can_create_a_pastor_login(self):
        self._as_staff()
        self.client.post(reverse("admin_officiant_login", args=[self.other.id]), {
            "login_action": "create", "username": "otherpastor", "email": "other@church.org",
            "password": "Long-enough-pass-42",
        })
        self.other.refresh_from_db()
        self.assertIsNotNone(self.other.user)
        self.assertFalse(self.other.user.is_staff)
        self.assertTrue(self.other.user.check_password("Long-enough-pass-42"))

    # --- schedule ----------------------------------------------------------------

    def test_schedule_lists_only_my_services(self):
        mine = self._baptism("Mine", status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.pastor)
        self._baptism("Theirs", status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.other)
        self._as_pastor()
        response = self.client.get(reverse("pastor_schedule"))
        self.assertContains(response, str(mine.person))
        self.assertNotContains(response, "Theirs Candidate")
        sheet = self.client.get(reverse("pastor_day_sheet", args=[self.day.isoformat()]))
        self.assertContains(sheet, str(mine.person))
        self.assertNotContains(sheet, "Theirs Candidate")

    # --- clashes -----------------------------------------------------------------

    def test_staff_cannot_book_a_pastor_who_is_away(self):
        OfficiantUnavailability.objects.create(officiant=self.pastor, start_date=self.day - timedelta(days=1),
                                               end_date=self.day + timedelta(days=1), reason="Travelling")
        wedding = self._wedding()
        self._as_staff()
        response = self.client.post(reverse("admin_wedding_review", args=[wedding.id]), {
            "action": "schedule", "available_slot": str(self.wedding_slot.id), "officiant_id": str(self.pastor.id),
        }, follow=True)
        wedding.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.APPROVED)
        self.assertIsNone(wedding.officiant_obj)
        self.assertContains(response, "Travelling")

    def test_staff_cannot_book_a_pastor_twice_at_the_same_time(self):
        other_wedding = self._counselled_wedding(wedding_time=self.noon)
        CounsellingSession.objects.create(wedding=other_wedding, officiant=self.pastor, date=self.day, time=self.noon)
        wedding = Wedding.objects.create(
            groom=Person.objects.create(first_name="Sam", last_name="Two", gender="Male", date_of_birth=date(1990, 1, 1)),
            bride=Person.objects.create(first_name="Sara", last_name="Two", gender="Female", date_of_birth=date(1990, 1, 1)),
            status=SacramentStatus.APPROVED,
        )
        self._as_staff()
        response = self.client.post(reverse("admin_wedding_review", args=[wedding.id]), {
            "action": "schedule", "available_slot": str(self.wedding_slot.id), "officiant_id": str(self.pastor.id),
        }, follow=True)
        wedding.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.APPROVED)
        self.assertContains(response, "already has")

    def test_same_day_other_time_is_allowed_with_a_warning(self):
        from datetime import time as dtime

        self._baptism("Morning", status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.pastor)
        CounsellingSession.objects.create(wedding=self._counselled_wedding(), officiant=self.pastor,
                                          date=self.day, time=dtime(9, 0))
        wedding = Wedding.objects.create(
            groom=Person.objects.create(first_name="Sam", last_name="Two", gender="Male", date_of_birth=date(1990, 1, 1)),
            bride=Person.objects.create(first_name="Sara", last_name="Two", gender="Female", date_of_birth=date(1990, 1, 1)),
            status=SacramentStatus.APPROVED,
        )
        self._as_staff()
        response = self.client.post(reverse("admin_wedding_review", args=[wedding.id]), {
            "action": "schedule", "available_slot": str(self.wedding_slot.id), "officiant_id": str(self.pastor.id),
        }, follow=True)
        wedding.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.SCHEDULED)
        self.assertEqual(wedding.officiant_obj, self.pastor)
        self.assertContains(response, "also has")
        self.assertTrue(MemberNotification.objects.filter(user=self.pastor_user).exists())

    # --- declining and reassigning -----------------------------------------------

    def test_decline_needs_a_reason_then_clears_the_officiant(self):
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.pastor,
                                officiant=str(self.pastor))
        self._as_pastor()
        url = reverse("pastor_decline", args=["baptism", baptism.id])
        self.client.post(url, {"reason": ""})
        baptism.refresh_from_db()
        self.assertEqual(baptism.officiant_obj, self.pastor)

        self.client.post(url, {"reason": "Attending a funeral"})
        baptism.refresh_from_db()
        self.assertIsNone(baptism.officiant_obj)
        self.assertEqual(baptism.officiant, "")
        self.assertEqual(baptism.status, SacramentStatus.SCHEDULED)
        entry = BaptismStatusHistory.objects.get(baptism=baptism, action="officiant_declined")
        self.assertIn("Attending a funeral", entry.comment)

        self._as_staff()
        dashboard = self.client.get(reverse("admin_dashboard"))
        self.assertContains(dashboard, str(baptism.person))

    def test_declined_day_becomes_unavailable_for_that_pastor(self):
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.pastor,
                                officiant=str(self.pastor))
        self._as_pastor()
        self.client.post(reverse("pastor_decline", args=["baptism", baptism.id]), {"reason": "Travelling"})
        away = OfficiantUnavailability.objects.get(officiant=self.pastor)
        self.assertEqual((away.start_date, away.end_date), (self.day, self.day))
        self.assertEqual(away.reason, "Travelling")

        # The office cannot give the same pastor this service (or another) back on that day...
        self._as_staff()
        self.client.post(reverse("admin_assign_officiant", args=["baptism", baptism.id]),
                         {"officiant_id": str(self.pastor.id)})
        baptism.refresh_from_db()
        self.assertIsNone(baptism.officiant_obj)
        # ...but another pastor is fine, and the day stays open for the church.
        self.client.post(reverse("admin_assign_officiant", args=["baptism", baptism.id]),
                         {"officiant_id": str(self.other.id)})
        baptism.refresh_from_db()
        self.assertEqual(baptism.officiant_obj, self.other)
        self.assertFalse(BlackoutDate.objects.filter(date=self.day).exists())

    def test_pastor_accepts_an_assignment(self):
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.pastor,
                                officiant=str(self.pastor))
        self.assertTrue(baptism.awaiting_officiant_reply)
        self._as_pastor()
        self.assertContains(self.client.get(reverse("pastor_dashboard")), "please accept or decline")
        self.assertContains(self.client.get(reverse("pastor_schedule")), "Awaiting your reply")

        self._as_staff()
        self.assertContains(self.client.get(reverse("admin_dashboard")), "Waiting for the pastor")

        self._as_pastor()
        self.client.post(reverse("pastor_accept", args=["baptism", baptism.id]))
        baptism.refresh_from_db()
        self.assertIsNotNone(baptism.officiant_confirmed_at)
        self.assertTrue(BaptismStatusHistory.objects.filter(baptism=baptism, action="officiant_accepted").exists())
        self.assertNotContains(self.client.get(reverse("pastor_schedule")), "Awaiting your reply")
        self._as_staff()
        self.assertNotContains(self.client.get(reverse("admin_dashboard")), "Waiting for the pastor")

    def test_new_pastor_or_new_date_needs_a_new_acceptance(self):
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.pastor,
                                officiant=str(self.pastor))
        baptism.officiant_confirmed_at = timezone.now()
        baptism.save()
        baptism = Baptism.objects.get(pk=baptism.pk)
        baptism.baptism_date = self.day + timedelta(days=7)
        baptism.save(update_fields=["baptism_date"])
        baptism.refresh_from_db()
        self.assertIsNone(baptism.officiant_confirmed_at)

        baptism.officiant_confirmed_at = timezone.now()
        baptism.save()
        self._as_staff()
        self.client.post(reverse("admin_assign_officiant", args=["baptism", baptism.id]),
                         {"officiant_id": str(self.other.id)})
        baptism.refresh_from_db()
        self.assertEqual(baptism.officiant_obj, self.other)
        self.assertIsNone(baptism.officiant_confirmed_at)
        self.assertTrue(baptism.awaiting_officiant_reply)

    def test_pastor_confirms_the_service_took_place(self):
        today = timezone.localdate()
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=today, officiant_obj=self.pastor,
                                officiant=str(self.pastor))
        self._as_pastor()
        self.assertContains(self.client.get(reverse("pastor_dashboard")), "Confirm services that took place")
        self.client.post(reverse("pastor_mark_held", args=["baptism", baptism.id]), {"note": "Three witnesses"})
        baptism.refresh_from_db()
        self.assertIsNotNone(baptism.held_confirmed_at)
        self.assertEqual(baptism.held_note, "Three witnesses")
        self.assertIsNotNone(baptism.officiant_confirmed_at)  # serving it counts as accepting it
        self.assertEqual(baptism.status, SacramentStatus.SCHEDULED)  # the office still records it
        self.assertTrue(BaptismStatusHistory.objects.filter(baptism=baptism, action="officiant_held").exists())

        self._as_staff()
        self.assertContains(self.client.get(reverse("admin_dashboard")), "Ready to record")
        self.assertContains(self.client.get(reverse("admin_baptism_review", args=[baptism.id])), "Three witnesses")

    def test_service_cannot_be_confirmed_before_its_date_or_by_another_pastor(self):
        future = self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=timezone.localdate() + timedelta(days=3),
                               officiant_obj=self.pastor, officiant=str(self.pastor))
        theirs = self._baptism("Theirs", status=SacramentStatus.SCHEDULED, baptism_date=timezone.localdate(),
                               officiant_obj=self.other)
        self._as_pastor()
        self.client.post(reverse("pastor_mark_held", args=["baptism", future.id]))
        future.refresh_from_db()
        self.assertIsNone(future.held_confirmed_at)
        self.assertEqual(self.client.post(reverse("pastor_mark_held", args=["baptism", theirs.id])).status_code, 404)

    def test_pastor_cannot_accept_someone_elses_service(self):
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.other)
        self._as_pastor()
        response = self.client.post(reverse("pastor_accept", args=["baptism", baptism.id]))
        self.assertEqual(response.status_code, 404)

    def test_pastor_cannot_decline_someone_elses_service(self):
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.other)
        self._as_pastor()
        response = self.client.post(reverse("pastor_decline", args=["baptism", baptism.id]), {"reason": "No"})
        self.assertEqual(response.status_code, 404)

    def test_reassigning_notifies_the_new_pastor(self):
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.other)
        self._as_staff()
        self.client.post(reverse("admin_assign_officiant", args=["baptism", baptism.id]),
                         {"officiant_id": str(self.pastor.id)})
        baptism.refresh_from_db()
        self.assertEqual(baptism.officiant_obj, self.pastor)
        self.assertTrue(MemberNotification.objects.filter(user=self.pastor_user).exists())

    # --- availability and tasks ----------------------------------------------------

    def test_marking_away_lists_services_already_booked(self):
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.pastor)
        self._as_pastor()
        response = self.client.post(reverse("pastor_availability"), {
            "start_date": self.day.isoformat(), "end_date": self.day.isoformat(), "reason": "Conference",
        }, follow=True)
        self.assertEqual(self.pastor.unavailability.count(), 1)
        self.assertContains(response, str(baptism.person))
        self.assertContains(response, "already have services")

    # --- safeguards: declines reaching staff, closed counselling ----

    def test_declined_approved_wedding_needs_an_officiant(self):
        wedding = self._wedding(status=SacramentStatus.APPROVED, officiant_obj=self.pastor, officiant=str(self.pastor))
        plain_approved = Wedding.objects.create(
            groom=Person.objects.create(first_name="Other", last_name="Groom", gender="Male", date_of_birth=date(1990, 1, 1)),
            bride=Person.objects.create(first_name="Other", last_name="Bride", gender="Female", date_of_birth=date(1990, 1, 1)),
            status=SacramentStatus.APPROVED)
        self._as_pastor()
        self.client.post(reverse("pastor_decline", args=["wedding", wedding.id]), {"reason": "Travelling"})
        self._as_staff()
        titles = [item["title"] for item in self.client.get(reverse("admin_dashboard")).context["needs_officiant"]]
        self.assertIn(f"Wedding of {wedding.groom} & {wedding.bride}", titles)
        self.assertNotIn(f"Wedding of {plain_approved.groom} & {plain_approved.bride}", titles)

    @override_settings(STAFF_NOTIFICATION_EMAIL="office@example.com",
                       EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_decline_emails_the_church_office(self):
        from django.core import mail
        baptism = self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=self.day, officiant_obj=self.pastor)
        self._as_pastor()
        self.client.post(reverse("pastor_decline", args=["baptism", baptism.id]), {"reason": "Attending a funeral"})
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["office@example.com"])
        self.assertIn("Attending a funeral", mail.outbox[0].alternatives[0][0])
        self.assertIn(reverse("admin_baptism_review", args=[baptism.id]), mail.outbox[0].alternatives[0][0])

    def test_counselling_is_locked_once_the_wedding_is_married(self):
        wedding = self._counselled_wedding()
        session = CounsellingSession.objects.create(wedding=wedding, officiant=self.pastor, date=self.day - timedelta(days=30),
                                                    status=CounsellingSession.HELD, notes="First talk")
        Wedding.objects.filter(id=wedding.id).update(status=SacramentStatus.MARRIED)
        response = self._couple(wedding, action="record", session_id=str(session.id), outcome="Missed", notes="Changed")
        self.assertContains(response, "no longer open")
        self.assertNotContains(response, 'value="record"')
        session.refresh_from_db()
        self.assertEqual((session.status, session.notes), (CounsellingSession.HELD, "First talk"))

    # --- counselling ----------------------------------------------------------------

    def test_only_the_counselling_pastor_opens_the_couple_page(self):
        wedding = self._counselled_wedding(counselling_pastor=self.other)
        self._as_pastor()
        self.assertEqual(self.client.get(reverse("pastor_counselling_couple", args=[wedding.id])).status_code, 404)

    def test_booking_notifies_the_couple_and_respects_clashes(self):
        wedding = self._counselled_wedding()
        session_day = self.today + timedelta(days=5)
        self._couple(wedding, action="book", date=session_day.isoformat(), time="15:00", location="Office")
        self.assertEqual(wedding.counselling_sessions.count(), 1)

        self._baptism(status=SacramentStatus.SCHEDULED, baptism_date=session_day + timedelta(days=1),
                      officiant_obj=self.pastor)
        OfficiantUnavailability.objects.create(officiant=self.pastor, start_date=session_day + timedelta(days=2),
                                               end_date=session_day + timedelta(days=2))
        response = self._couple(wedding, action="book", date=(session_day + timedelta(days=2)).isoformat(), time="15:00")
        self.assertContains(response, "unavailable")
        response = self._couple(wedding, action="book", date=session_day.isoformat(), time="15:00")
        self.assertContains(response, "already has")
        response = self._couple(wedding, action="book", date=(self.day + timedelta(days=1)).isoformat(), time="15:00")
        self.assertContains(response, "before the wedding date")
        self.assertEqual(wedding.counselling_sessions.count(), 1)

    def test_sign_off_needs_a_held_session_with_both_partners(self):
        wedding = self._counselled_wedding()
        session = CounsellingSession.objects.create(wedding=wedding, officiant=self.pastor,
                                                    date=self.today, time=self.noon)
        self._couple(wedding, action="record", session_id=str(session.id), outcome=CounsellingSession.HELD,
                     groom_attended="on", notes="Private: talked about finances")
        self._couple(wedding, action="sign_off")
        wedding.refresh_from_db()
        self.assertFalse(wedding.counselling_completed)

        self._couple(wedding, action="record", session_id=str(session.id), outcome=CounsellingSession.HELD,
                     groom_attended="on", bride_attended="on", notes="Private: talked about finances")
        self._couple(wedding, action="sign_off")
        wedding.refresh_from_db()
        self.assertTrue(wedding.counselling_completed)
        self.assertEqual(WeddingStatusHistory.objects.get(wedding=wedding, action="counselling_signed_off").actor,
                         self.pastor_user)

    def test_staff_cannot_mark_married_without_the_sign_off(self):
        wedding = self._counselled_wedding(wedding_date=self.today, civil_marriage_date=self.today,
                                           civil_marriage_certificate="civil_marriage_certificates/civ-1.pdf")
        self._as_staff()
        response = self.client.post(reverse("admin_wedding_review", args=[wedding.id]),
                                    {"action": "mark_married"}, follow=True)
        wedding.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.SCHEDULED)
        self.assertContains(response, "counselling pastor")

    def test_counselling_notes_stay_private_to_the_pastor(self):
        wrequest = WeddingRequest.objects.create(submitter=self.groom, partner=self.bride, submitter_role="groom",
                                                 status=SacramentStatus.APPROVED)
        wedding = self._counselled_wedding(wedding_request=wrequest)
        session = CounsellingSession.objects.create(
            wedding=wedding, officiant=self.pastor, date=self.today, time=self.noon,
            status=CounsellingSession.HELD, groom_attended=True, bride_attended=True, notes="SECRET-NOTE-TEXT")
        self._as_pastor()
        self.assertContains(self.client.get(reverse("pastor_counselling_session", args=[session.id])), "SECRET-NOTE-TEXT")
        self._as_staff()
        staff_page = self.client.get(reverse("admin_wedding_review", args=[wedding.id]))
        self.assertEqual(staff_page.status_code, 200)
        self.assertNotContains(staff_page, "SECRET-NOTE-TEXT")
        member_user = User.objects.create_user(username="groom", password="pw")
        MemberAccount.objects.create(user=member_user, person=self.groom)
        self.client.force_login(member_user)
        member_page = self.client.get(reverse("member_wedding_status", args=[wrequest.id]))
        self.assertEqual(member_page.status_code, 200)
        self.assertContains(member_page, "Pre-marital counselling")
        self.assertNotContains(member_page, "SECRET-NOTE-TEXT")

    def test_opening_a_session_starts_it_and_notes_can_be_taken(self):
        wedding = self._counselled_wedding()
        session = CounsellingSession.objects.create(wedding=wedding, officiant=self.pastor, date=self.today)
        self._as_pastor()
        url = reverse("pastor_counselling_session", args=[session.id])
        self.assertContains(self.client.get(reverse("pastor_counselling_couple", args=[wedding.id])), "Open session")

        # Notes cannot be saved until the session is opened.
        self.client.post(url, {"action": "save", "notes": "too early"})
        session.refresh_from_db()
        self.assertEqual(session.notes, "")

        self.client.post(url, {"action": "start"})
        session.refresh_from_db()
        self.assertIsNotNone(session.started_at)
        self.assertEqual(session.status, CounsellingSession.SCHEDULED)
        self.assertContains(self.client.get(reverse("pastor_counselling_couple", args=[wedding.id])), "Continue session")

        self.client.post(url, {"action": "save", "notes": "Talked about finances", "groom_attended": "on"})
        session.refresh_from_db()
        self.assertEqual((session.notes, session.status, session.groom_attended), ("Talked about finances", "Scheduled", True))

        # Nobody ticked: it cannot be "done"; that is a missed session.
        self.client.post(url, {"action": "done", "notes": "x"})
        session.refresh_from_db()
        self.assertEqual(session.status, CounsellingSession.SCHEDULED)

        self.client.post(url, {"action": "done", "notes": "Finances and family", "groom_attended": "on", "bride_attended": "on"})
        session.refresh_from_db()
        self.assertEqual(session.status, CounsellingSession.HELD)
        self.assertTrue(session.both_attended)
        self.assertTrue(WeddingStatusHistory.objects.filter(wedding=wedding, action="counselling_held").exists())

    def test_session_can_be_opened_any_time_without_changing_its_date_or_time(self):
        wedding = self._counselled_wedding()
        later = CounsellingSession.objects.create(wedding=wedding, officiant=self.pastor,
                                                  date=self.today + timedelta(days=2), time=self.noon)
        self._as_pastor()
        self.client.post(reverse("pastor_counselling_session", args=[later.id]), {"action": "start"})
        later.refresh_from_db()
        self.assertIsNotNone(later.started_at)
        # Opening it never changes the booked date or time.
        self.assertEqual((later.date, later.time), (self.today + timedelta(days=2), self.noon))

        theirs = CounsellingSession.objects.create(
            wedding=self._counselled_wedding(counselling_pastor=self.other), officiant=self.other, date=self.today)
        self.assertEqual(self.client.get(reverse("pastor_counselling_session", args=[theirs.id])).status_code, 404)

    def test_couple_details_pop_up_shows_contacts_and_ages(self):
        self.groom.phone, self.groom.email = "0788000111", "groom@example.com"
        self.groom.save()
        wedding = self._counselled_wedding()
        self._as_pastor()
        for page in (reverse("pastor_counselling"), reverse("pastor_counselling_couple", args=[wedding.id])):
            response = self.client.get(page)
            self.assertContains(response, f'id="couple-{wedding.id}"')
            self.assertContains(response, "0788000111")
            self.assertContains(response, "groom@example.com")
            self.assertContains(response, f"{age_on(self.groom, self.today)} years")

    def test_cancelling_the_wedding_cancels_future_sessions(self):
        wedding = self._counselled_wedding()
        held = CounsellingSession.objects.create(wedding=wedding, officiant=self.pastor, date=self.today,
                                                 status=CounsellingSession.HELD)
        future = CounsellingSession.objects.create(wedding=wedding, officiant=self.pastor,
                                                   date=self.today + timedelta(days=3))
        self._as_staff()
        self.client.post(reverse("admin_wedding_review", args=[wedding.id]),
                         {"action": "cancel", "admin_comment": "Couple withdrew"})
        wedding.refresh_from_db()
        held.refresh_from_db()
        future.refresh_from_db()
        self.assertEqual(wedding.status, SacramentStatus.CANCELLED)
        self.assertEqual(held.status, CounsellingSession.HELD)
        self.assertEqual(future.status, CounsellingSession.CANCELLED)

    def test_deleting_an_officiant_removes_a_pastor_only_login(self):
        from base.services.deletion import build_report

        report = build_report("officiant", self.pastor)
        self.assertTrue(any("Pastor portal login" in line for line in report.removed))


class AccountCreationTests(TestCase):
    """The Accounts page creates member, pastor and (superusers only) staff logins."""

    def setUp(self):
        self.staff = User.objects.create_user(username="office", password="pw", is_staff=True)
        self.superuser = User.objects.create_user(username="boss", password="pw", is_staff=True, is_superuser=True)
        self.member = Person.objects.create(first_name="Mia", last_name="Member", gender="Female",
                                            date_of_birth=date(1990, 1, 1), is_member=True)
        self.officiant = Officiant.objects.create(name="Paul Officiant", title="Pastor")
        self.password = "Long-enough-pass-42"

    def _create(self, **data):
        data.setdefault("password", self.password)
        data.setdefault("confirm_password", data["password"])
        return self.client.post(reverse("admin_user_create"), data, follow=True)

    def test_page_and_button_render(self):
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(reverse("admin_user_list")), reverse("admin_user_create"))
        page = self.client.get(reverse("admin_user_create"))
        self.assertContains(page, "Mia Member")
        self.assertContains(page, "Paul Officiant")
        self.assertNotContains(page, 'value="staff"')

    def test_member_account_links_the_person(self):
        self.client.force_login(self.staff)
        self._create(account_type="member", person_id=str(self.member.id), username="mia", email="mia@example.com")
        user = User.objects.get(username="mia")
        self.assertEqual(user.member_account.person, self.member)
        self.assertFalse(user.is_staff)
        self.assertTrue(user.check_password(self.password))

    def test_pastor_login_links_the_officiant(self):
        self.client.force_login(self.staff)
        self._create(account_type="pastor", officiant_id=str(self.officiant.id), username="paul", email="paul@church.org")
        self.officiant.refresh_from_db()
        self.assertEqual(self.officiant.user.username, "paul")
        self.assertFalse(self.officiant.user.is_staff)

    def test_only_superusers_create_staff(self):
        self.client.force_login(self.staff)
        self._create(account_type="staff", first_name="Sneaky", username="sneaky")
        self.assertFalse(User.objects.filter(username="sneaky").exists())
        self.client.force_login(self.superuser)
        self._create(account_type="staff", first_name="Clara", username="clara")
        self.assertTrue(User.objects.get(username="clara").is_staff)

    def test_bad_input_creates_nothing(self):
        self.client.force_login(self.staff)
        self._create(account_type="member", person_id=str(self.member.id), username="office")  # taken
        self._create(account_type="member", person_id=str(self.member.id), username="x1", confirm_password="other")
        self._create(account_type="member", person_id=str(self.member.id), username="x2", password="123",
                     confirm_password="123")
        self._create(account_type="member", username="x3")
        self.assertFalse(MemberAccount.objects.exists())


class UniqueLoginIdentityTests(TestCase):
    """No two logins share a username or an email (ignoring case); pastors must have an email."""

    def setUp(self):
        self.staff = User.objects.create_user(username="office", password="pw", is_staff=True, email="office@church.org")
        self.member = Person.objects.create(first_name="Mia", last_name="Member", gender="Female",
                                            date_of_birth=date(1990, 1, 1), is_member=True)
        self.officiant = Officiant.objects.create(name="Paul Officiant", title="Pastor")
        self.client.force_login(self.staff)
        self.password = "Long-enough-pass-42"

    def _create(self, **data):
        data.update(password=self.password, confirm_password=self.password)
        return self.client.post(reverse("admin_user_create"), data, follow=True)

    def test_username_differing_only_in_case_is_refused(self):
        response = self._create(account_type="member", person_id=str(self.member.id), username="OFFICE")
        self.assertContains(response, "already taken")
        self.assertFalse(MemberAccount.objects.exists())

    def test_email_used_by_another_account_is_refused(self):
        response = self._create(account_type="member", person_id=str(self.member.id), username="mia",
                                email="Office@Church.org")
        self.assertContains(response, "already used by someone else")
        self.assertFalse(User.objects.filter(username="mia").exists())

    def test_pastor_needs_an_email(self):
        response = self._create(account_type="pastor", officiant_id=str(self.officiant.id), username="paul")
        self.assertContains(response, "email address is required")
        self.officiant.refresh_from_db()
        self.assertIsNone(self.officiant.user)
        self.client.post(reverse("admin_officiant_login", args=[self.officiant.id]),
                         {"login_action": "create", "username": "paul", "email": "", "password": self.password})
        self.officiant.refresh_from_db()
        self.assertIsNone(self.officiant.user)
        self._create(account_type="pastor", officiant_id=str(self.officiant.id), username="paul", email="paul@church.org")
        self.officiant.refresh_from_db()
        self.assertEqual(self.officiant.user.email, "paul@church.org")

    def test_editing_an_account_cannot_take_another_email(self):
        other = User.objects.create_user(username="other", password="pw", email="other@church.org")
        self.client.post(reverse("admin_user_edit", args=[other.id]),
                         {"action": "account", "username": "other", "email": "OFFICE@church.org", "is_active": "on"})
        other.refresh_from_db()
        self.assertEqual(other.email, "other@church.org")
        # Keeping your own email is fine.
        self.client.post(reverse("admin_user_edit", args=[other.id]),
                         {"action": "account", "username": "other2", "email": "other@church.org", "is_active": "on"})
        other.refresh_from_db()
        self.assertEqual(other.username, "other2")


class SystemDashboardTests(TestCase):
    """Superusers get a system dashboard; church staff keep the church dashboard and cannot touch admin accounts."""

    def setUp(self):
        self.superuser = User.objects.create_user(username="root", password="pw", is_staff=True, is_superuser=True,
                                                  email="root@church.org")
        self.staff = User.objects.create_user(username="office", password="pw", is_staff=True, email="office@church.org")

    def test_each_admin_lands_on_their_own_dashboard(self):
        response = self.client.post(reverse("login"), {"username": "root", "password": "pw"})
        self.assertRedirects(response, reverse("system_dashboard"), fetch_redirect_response=False)
        self.client.logout()
        response = self.client.post(reverse("login"), {"username": "office", "password": "pw"})
        self.assertRedirects(response, reverse("admin_dashboard"), fetch_redirect_response=False)

    def test_church_staff_cannot_open_system_pages(self):
        self.client.force_login(self.staff)
        for name in ("system_dashboard", "system_login_history", "system_analytics"):
            self.assertRedirects(self.client.get(reverse(name)), reverse("admin_dashboard"), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("admin_dashboard")).status_code, 200)

    def test_system_dashboard_shows_admins_checks_and_failed_sign_ins(self):
        for _ in range(5):
            self.client.post(reverse("login"), {"username": "office", "password": "wrong"})
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("system_dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Who has admin access")
        self.assertNotContains(response, "Needs your attention")
        self.assertContains(response, reverse("system_analytics"))  # menu link
        response = self.client.get(reverse("system_analytics"))
        self.assertContains(response, "Debug mode is off")
        self.assertContains(response, "5 failed sign-ins in 24 hours for account &#x27;office&#x27;")
        history = self.client.get(reverse("system_login_history") + "?result=failed")
        self.assertContains(history, "office")
        self.assertEqual(LoginEvent.objects.filter(succeeded=False).count(), 5)

    def test_sign_ins_no_longer_flood_the_staff_bell(self):
        from base.models import ActivityLog

        self.client.post(reverse("login"), {"username": "office", "password": "pw"})
        self.assertTrue(LoginEvent.objects.filter(user=self.staff, succeeded=True).exists())
        self.assertFalse(ActivityLog.objects.filter(action="login").exists())

    def test_church_staff_cannot_change_admin_accounts(self):
        self.client.force_login(self.staff)
        self.client.post(reverse("admin_user_edit", args=[self.superuser.id]), {
            "action": "account", "username": "root", "email": "root@church.org", "new_password": "Hijacked-pass-99",
            "is_active": "on",
        })
        self.superuser.refresh_from_db()
        self.assertFalse(self.superuser.check_password("Hijacked-pass-99"))
        self.client.post(reverse("admin_user_toggle_active", args=[self.superuser.id]))
        self.client.post(reverse("admin_user_bulk_action"), {"bulk_action": "delete", "selected_ids": [self.superuser.id]})
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_active)
        # Member accounts are still theirs to manage.
        member = User.objects.create_user(username="member1", password="pw")
        self.client.post(reverse("admin_user_toggle_active", args=[member.id]))
        member.refresh_from_db()
        self.assertFalse(member.is_active)


class SystemBackupTests(TransactionTestCase):
    """Runs outside a wrapping transaction, like a real request, so SQLite can copy the database."""

    def setUp(self):
        self.superuser = User.objects.create_user(username="root", password="pw", is_staff=True, is_superuser=True)

    def test_backup_creates_a_downloadable_copy(self):
        from unittest import mock

        from base.services import system_health

        folder = tempfile.mkdtemp()
        from pathlib import Path

        with mock.patch.object(system_health, "backup_dir", lambda: Path(folder)):
            self.client.force_login(self.superuser)
            self.client.post(reverse("system_backup"))
            backups = system_health.list_backups()
            self.assertEqual(len(backups), 1)
            download = self.client.get(reverse("system_backup_download", args=[backups[0]["name"]]))
            self.assertEqual(download.status_code, 200)
            download.close()
            self.assertEqual(self.client.get(reverse("system_backup_download", args=["..%2Fdb.sqlite3"])).status_code, 404)


class PastorProfileTests(TestCase):
    """Pastors keep a profile like members: title, names, gender, contact details, photo and login details."""

    def setUp(self):
        self.user = User.objects.create_user(username="regis", password="Old-pass-12345", email="regis@church.org")
        self.officiant = Officiant.objects.create(name="Pst. Regis Ntwari", title="Pst.", user=self.user)
        self.client.force_login(self.user)

    def _post(self, **data):
        return self.client.post(reverse("pastor_account"), data, follow=True)

    def test_a_title_typed_into_the_name_is_split_out(self):
        self.assertEqual((self.officiant.first_name, self.officiant.last_name), ("Regis", "Ntwari"))
        self.assertEqual(str(self.officiant), "Pst. Regis Ntwari")

    def test_profile_page_renders_with_pastor_badge(self):
        response = self.client.get(reverse("pastor_account"))
        self.assertContains(response, "Pastor Details")
        self.assertContains(response, "Ntwari")

    def test_pastor_edits_title_and_names(self):
        self._post(action="personal", title="Rev.", first_name="Regis", last_name="Ntwari Mugisha", gender="Male")
        self.officiant.refresh_from_db()
        self.user.refresh_from_db()
        self.assertEqual(str(self.officiant), "Rev. Regis Ntwari Mugisha")
        self.assertEqual(self.officiant.gender, "Male")
        self.assertEqual(self.user.last_name, "Ntwari Mugisha")

    def test_names_are_required_and_unique(self):
        Officiant.objects.create(first_name="Paul", last_name="Other", title="Pastor")
        self._post(action="personal", title="Pst.", first_name="", last_name="Ntwari")
        self._post(action="personal", title="Pst.", first_name="paul", last_name="other")
        self.officiant.refresh_from_db()
        self.assertEqual(self.officiant.name, "Regis Ntwari")

    def test_contact_details_and_bad_phone(self):
        self._post(action="contact", phone="+250 788 000 000", address="Kigali")
        self.officiant.refresh_from_db()
        self.assertEqual(self.officiant.phone, "+250 788 000 000")
        self._post(action="contact", phone="call me", address="Kigali")
        self.officiant.refresh_from_db()
        self.assertEqual(self.officiant.phone, "+250 788 000 000")

    def test_account_email_cannot_be_removed_or_shared(self):
        User.objects.create_user(username="other", password="pw", email="taken@church.org")
        self._post(action="account", username="regis", email="")
        self._post(action="account", username="regis", email="TAKEN@church.org")
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "regis@church.org")
        self._post(action="account", username="regis.n", email="regis.n@church.org")
        self.user.refresh_from_db()
        self.assertEqual((self.user.username, self.user.email), ("regis.n", "regis.n@church.org"))

    def test_password_change_needs_the_current_password(self):
        self._post(action="password", current_password="wrong", new_password="New-pass-67890", confirm_password="New-pass-67890")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("Old-pass-12345"))
        self._post(action="password", current_password="Old-pass-12345", new_password="New-pass-67890",
                   confirm_password="New-pass-67890")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("New-pass-67890"))

    def test_staff_form_uses_first_and_last_name(self):
        staff = User.objects.create_user(username="office", password="pw", is_staff=True)
        self.client.force_login(staff)
        self.client.post(reverse("admin_officiant_create"), {"title": "Bishop", "first_name": "Anne", "last_name": "Uwase",
                                                             "gender": "Female", "phone": ""})
        created = Officiant.objects.get(last_name="Uwase")
        self.assertEqual(str(created), "Bishop Anne Uwase")
        self.assertContains(self.client.get(reverse("admin_officiant_edit", args=[created.id])), 'value="Anne"')


class PastorIsToldAboutAssignmentsTests(TestCase):
    """Every way staff can give a pastor a service or a couple to counsel reaches the pastor: bell and email."""

    def setUp(self):
        from datetime import time as dtime

        self.today = timezone.localdate()
        self.staff = User.objects.create_user(username="office", password="pw", is_staff=True)
        self.pastor_user = User.objects.create_user(username="pastor", password="pw", email="pastor@church.org")
        self.pastor = Officiant.objects.create(first_name="Regis", last_name="Ntwari", title="Pst.", user=self.pastor_user)
        self.other = Officiant.objects.create(first_name="Paul", last_name="Other", title="Pastor")
        self.client.force_login(self.staff)
        self.day = self.today + timedelta(days=10)
        self.groom = Person.objects.create(first_name="Gabriel", last_name="Couple", gender="Male", date_of_birth=date(1995, 1, 1))
        self.bride = Person.objects.create(first_name="Bella", last_name="Couple", gender="Female", date_of_birth=date(1996, 1, 1))
        self.slots = {
            kind: AvailableSlot.objects.create(activity_type=kind, date=self.day, time=dtime(hour, 0))
            for kind, hour in ((AvailableSlot.ACTIVITY_BAPTISM, 8), (AvailableSlot.ACTIVITY_DEDICATION, 10),
                               (AvailableSlot.ACTIVITY_WEDDING, 14))
        }

    def _told(self, *words):
        from django.core import mail

        bell = list(MemberNotification.objects.filter(user=self.pastor_user).values_list("message", flat=True))
        emails = [m for m in mail.outbox if "pastor@church.org" in m.to]
        for word in words:
            self.assertTrue(any(word in text for text in bell), f"bell is missing {word!r}: {bell}")
        self.assertTrue(emails, "no email reached the pastor")
        return bell

    def test_scheduling_a_baptism(self):
        person = Person.objects.create(first_name="Ana", last_name="Candidate", gender="Female", date_of_birth=date(1998, 1, 1))
        baptism = Baptism.objects.create(person=person, status=SacramentStatus.APPROVED)
        self.client.post(reverse("admin_baptism_review", args=[baptism.id]), {
            "action": "schedule", "available_slot": str(self.slots[AvailableSlot.ACTIVITY_BAPTISM].id),
            "officiant_id": str(self.pastor.id),
        })
        self._told("Ana Candidate")

    def test_scheduling_a_dedication(self):
        child = Person.objects.create(first_name="Baby", last_name="Couple", gender="Female",
                                      date_of_birth=self.today - timedelta(days=200), is_child_profile=True)
        dedication = BabyDedication.objects.create(child=child, father=self.groom, mother=self.bride,
                                                   status=SacramentStatus.APPROVED, scripture_reference="Prov 22:6")
        self.client.post(reverse("admin_dedication_review", args=[dedication.id]), {
            "action": "schedule", "available_slot": str(self.slots[AvailableSlot.ACTIVITY_DEDICATION].id),
            "officiant_id": str(self.pastor.id),
        })
        dedication.refresh_from_db()
        self.assertEqual(dedication.officiant_obj, self.pastor)
        self._told("Baby Couple")

    def test_scheduling_a_wedding_also_makes_them_the_counselling_pastor(self):
        wedding = Wedding.objects.create(groom=self.groom, bride=self.bride, status=SacramentStatus.APPROVED)
        self.client.post(reverse("admin_wedding_review", args=[wedding.id]), {
            "action": "schedule", "available_slot": str(self.slots[AvailableSlot.ACTIVITY_WEDDING].id),
            "officiant_id": str(self.pastor.id),
        })
        bell = self._told("officiating the wedding", "counselling pastor")
        self.assertEqual(len(bell), 2)

    def test_changing_the_officiant(self):
        person = Person.objects.create(first_name="Ben", last_name="Candidate", gender="Male", date_of_birth=date(1998, 1, 1))
        baptism = Baptism.objects.create(person=person, status=SacramentStatus.SCHEDULED, baptism_date=self.day,
                                         officiant_obj=self.other)
        self.client.post(reverse("admin_assign_officiant", args=["baptism", baptism.id]), {"officiant_id": str(self.pastor.id)})
        self._told("Ben Candidate")

    def test_being_made_counselling_pastor_separately(self):
        wedding = Wedding.objects.create(groom=self.groom, bride=self.bride, status=SacramentStatus.SCHEDULED,
                                         wedding_date=self.day, officiant_obj=self.other, counselling_pastor=self.other)
        self.client.post(reverse("admin_assign_counselling_pastor", args=[wedding.id]), {"officiant_id": str(self.pastor.id)})
        wedding.refresh_from_db()
        self.assertEqual(wedding.counselling_pastor, self.pastor)
        self._told("counselling pastor")

    def test_the_notice_shows_on_the_pastor_bell(self):
        wedding = Wedding.objects.create(groom=self.groom, bride=self.bride, status=SacramentStatus.APPROVED)
        self.client.post(reverse("admin_wedding_review", args=[wedding.id]), {
            "action": "schedule", "available_slot": str(self.slots[AvailableSlot.ACTIVITY_WEDDING].id),
            "officiant_id": str(self.pastor.id),
        })
        self.client.force_login(self.pastor_user)
        page = self.client.get(reverse("pastor_dashboard"))
        self.assertEqual(page.context["member_notif_unread_count"], 2)
        self.assertContains(self.client.get(reverse("pastor_notifications")), "Gabriel Couple")


class DeletionOverrideTests(TestCase):
    """A superuser can delete past the blockers; every override is handled and recorded."""

    def setUp(self):
        self.staff = User.objects.create_user(username="ovr-staff", password="pw", is_staff=True)
        self.superuser = User.objects.create_superuser(username="ovr-super", password="pw")
        self.client.force_login(self.superuser)
        self.officiant = Officiant.objects.create(first_name="Paul", last_name="Officiant", title="Pastor")
        self.person = Person.objects.create(first_name="Esi", last_name="Member", gender="Male",
                                            date_of_birth=date(1990, 1, 1), is_member=True)
        self.spouse = Person.objects.create(first_name="Eliana", last_name="Spouse", gender="Female",
                                            date_of_birth=date(1991, 1, 1))
        self.baptism = Baptism.objects.create(person=self.person, status=SacramentStatus.COMPLETED,
                                              baptism_date=timezone.localdate(), officiant_obj=self.officiant,
                                              officiant=str(self.officiant))
        self.certificate = Certificate.objects.create(
            certificate_number="CHR-OVR-1", service_type=Certificate.BAPTISM,
            content_type=ContentType.objects.get_for_model(Baptism), object_id=self.baptism.id,
            design_template="baptism_og", is_valid=True,
        )

    def _delete(self, kind, obj, override=True, user=None):
        if user:
            self.client.force_login(user)
        data = {"action": "delete", "reason": "Duplicate entered by mistake"}
        if override:
            data["override"] = "on"
        return self.client.post(reverse("admin_delete_review", args=[kind, obj.id]), data, follow=True)

    def test_review_page_says_what_an_override_does(self):
        response = self.client.get(reverse("admin_delete_review", args=["baptism", self.baptism.id]))
        self.assertContains(response, "If you delete anyway")
        self.assertContains(response, "CHR-OVR-1 is revoked")
        self.assertContains(response, "Delete anyway (override)")

    def test_without_ticking_override_nothing_is_deleted(self):
        self._delete("baptism", self.baptism, override=False)
        self.assertTrue(Baptism.objects.filter(id=self.baptism.id).exists())

    def test_church_staff_cannot_override(self):
        self._delete("baptism", self.baptism, user=self.staff)
        self.assertTrue(Baptism.objects.filter(id=self.baptism.id).exists())

    def test_completed_baptism_is_deleted_and_its_certificate_revoked(self):
        response = self._delete("baptism", self.baptism)
        self.assertContains(response, "deleted by override")
        self.assertFalse(Baptism.objects.filter(id=self.baptism.id).exists())
        self.certificate.refresh_from_db()
        self.assertFalse(self.certificate.is_valid)
        self.assertIn("Duplicate entered by mistake", self.certificate.revoked_reason)
        record = DeletedRecord.objects.get(record_id=str(self.baptism.id))
        self.assertEqual(len(record.snapshot["override"]["rules_overridden"]), 2)  # completed + valid certificate
        listing = self.client.get(reverse("admin_deleted_records"))
        self.assertContains(listing, "Rules overridden")

    def test_deleting_a_person_takes_records_that_need_them_and_unlinks_the_rest(self):
        user = User.objects.create_user(username="esi", password="pw")
        MemberAccount.objects.create(user=user, person=self.person)
        wedding = Wedding.objects.create(groom=self.person, bride=self.spouse, status=SacramentStatus.MARRIED,
                                         wedding_date=timezone.localdate())
        child = Person.objects.create(first_name="Baby", last_name="Member", gender="Female",
                                      date_of_birth=timezone.localdate() - timedelta(days=100), is_child_profile=True)
        dedication = BabyDedication.objects.create(child=child, father=self.person, mother=self.spouse,
                                                   status=SacramentStatus.SCHEDULED)
        self._delete("member", self.person)
        self.assertFalse(Person.objects.filter(id=self.person.id).exists())
        self.assertFalse(Baptism.objects.filter(id=self.baptism.id).exists())
        self.assertFalse(Wedding.objects.filter(id=wedding.id).exists())
        self.assertFalse(User.objects.filter(username="esi").exists())
        dedication.refresh_from_db()
        self.assertIsNone(dedication.father)
        self.assertEqual(dedication.mother, self.spouse)
        self.assertTrue(Person.objects.filter(id=self.spouse.id).exists())
        # Each record that went with the person has its own copy.
        self.assertEqual(DeletedRecord.objects.count(), 3)
        main = DeletedRecord.objects.get(record_id=str(self.person.id))
        self.assertEqual(len(main.snapshot["override"]["deleted_with_it"]), 2)

    def test_deleting_an_officiant_keeps_the_printed_name_on_their_services(self):
        self._delete("officiant", self.officiant)
        self.assertFalse(Officiant.objects.filter(id=self.officiant.id).exists())
        self.baptism.refresh_from_db()
        self.assertIsNone(self.baptism.officiant_obj)
        self.assertEqual(self.baptism.officiant, "Pastor Paul Officiant")

    def test_django_admin_site_cannot_delete_church_records(self):
        response = self.client.get(reverse("admin:base_baptism_delete", args=[self.baptism.id]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Baptism.objects.filter(id=self.baptism.id).exists())


class DeletedMarriageStatusTests(TestCase):
    """Deleting a marriage by override lets the administrator set each spouse's marital status."""

    def setUp(self):
        self.client.force_login(User.objects.create_superuser(username="root", password="pw"))
        self.groom = Person.objects.create(first_name="Gabriel", last_name="Couple", gender="Male", date_of_birth=date(1990, 1, 1),
                                           is_member=True, marital_status="Married", spouse_name="Bella Couple")
        self.bride = Person.objects.create(first_name="Bella", last_name="Couple", gender="Female", date_of_birth=date(1991, 1, 1),
                                           is_member=True, marital_status="Married", spouse_name="Gabriel Couple")
        self.wedding = Wedding.objects.create(groom=self.groom, bride=self.bride, status=SacramentStatus.MARRIED,
                                              wedding_date=timezone.localdate())

    def _delete(self, kind, obj, **choices):
        data = {"action": "delete", "reason": "Recorded by mistake", "override": "on"}
        data.update({f"marital_{person.id}": status for person, status in choices.items()} if choices else {})
        return self.client.post(reverse("admin_delete_review", args=[kind, obj.id]), data, follow=True)

    def test_review_page_offers_a_status_for_each_spouse(self):
        page = self.client.get(reverse("admin_delete_review", args=["wedding", self.wedding.id]))
        self.assertContains(page, "Marital status after deletion")
        self.assertContains(page, f'name="marital_{self.groom.id}"')
        self.assertContains(page, f'name="marital_{self.bride.id}"')
        self.assertContains(page, "Keep Married")

    def test_without_a_choice_spouses_become_single(self):
        self._delete("wedding", self.wedding)
        self.groom.refresh_from_db()
        self.assertEqual((self.groom.marital_status, self.groom.spouse_name), ("Single", ""))

    def test_choices_per_spouse_and_trail(self):
        self.client.post(reverse("admin_delete_review", args=["wedding", self.wedding.id]), {
            "action": "delete", "reason": "Recorded by mistake", "override": "on",
            f"marital_{self.groom.id}": "Divorced", f"marital_{self.bride.id}": "Married",
        })
        self.groom.refresh_from_db()
        self.bride.refresh_from_db()
        self.assertEqual((self.groom.marital_status, self.groom.spouse_name), ("Divorced", ""))
        self.assertEqual((self.bride.marital_status, self.bride.spouse_name), ("Married", "Gabriel Couple"))
        changes = DeletedRecord.objects.get(record_id=str(self.wedding.id)).snapshot["override"]["marital_status"]
        self.assertTrue(any("Divorced" in c for c in changes))
        self.assertTrue(any("kept Married" in c for c in changes))

    def test_deleting_a_married_person_asks_about_the_surviving_spouse(self):
        page = self.client.get(reverse("admin_delete_review", args=["member", self.groom.id]))
        self.assertContains(page, f'name="marital_{self.bride.id}"')
        self.assertNotContains(page, f'name="marital_{self.groom.id}"')
        self.client.post(reverse("admin_delete_review", args=["member", self.groom.id]), {
            "action": "delete", "reason": "Recorded by mistake", "override": "on",
            f"marital_{self.bride.id}": "Widowed",
        })
        self.bride.refresh_from_db()
        self.assertEqual((self.bride.marital_status, self.bride.spouse_name), ("Widowed", ""))


class PersonSearchTests(TestCase):
    """The wedding form finds the groom and bride by typing, instead of listing everyone."""

    def setUp(self):
        self.client.force_login(User.objects.create_user(username="office", password="pw", is_staff=True))
        today = timezone.localdate()
        self.john = Person.objects.create(first_name="John", last_name="Habimana", gender="Male",
                                          date_of_birth=date(1990, 1, 1), is_member=True, phone="0788111222")
        self.jane = Person.objects.create(first_name="Jane", last_name="Habimana", gender="Female", date_of_birth=date(1992, 1, 1))
        self.young = Person.objects.create(first_name="Johnny", last_name="Young", gender="Male",
                                           date_of_birth=today.replace(year=today.year - 16))
        self.kid = Person.objects.create(first_name="Johnson", last_name="Kid", gender="Male",
                                         date_of_birth=today.replace(year=today.year - 3), is_child_profile=True)
        self.gone = Person.objects.create(first_name="John", last_name="Inactive", gender="Male",
                                          date_of_birth=date(1980, 1, 1), is_active=False)

    def _search(self, **params):
        return self.client.get(reverse("admin_person_search"), params).json()["results"]

    def test_finds_by_name_and_filters_gender_children_and_inactive(self):
        names = [r["name"] for r in self._search(q="joh", gender="Male", purpose="wedding")]
        self.assertIn("John Habimana", names)
        self.assertIn("Johnny Young", names)
        self.assertNotIn("Johnson Kid", names)
        self.assertNotIn("John Inactive", names)
        self.assertEqual([r["name"] for r in self._search(q="habimana", gender="Female")], ["Jane Habimana"])

    def test_several_words_phone_and_short_queries(self):
        self.assertEqual([r["name"] for r in self._search(q="john habim")], ["John Habimana"])
        self.assertEqual([r["name"] for r in self._search(q="0788111")], ["John Habimana"])
        self.assertEqual(self._search(q="j"), [])

    def test_wedding_hints_and_excluding_the_other_partner(self):
        young = next(r for r in self._search(q="johnny", purpose="wedding") if r["name"] == "Johnny Young")
        self.assertIn(f"under {Wedding.MINIMUM_AGE}", young["warning"])
        names = [r["name"] for r in self._search(q="habimana", exclude=str(self.john.id))]
        self.assertEqual(names, ["Jane Habimana"])

    def test_members_only_staff_can_search(self):
        member = User.objects.create_user(username="member", password="pw")
        MemberAccount.objects.create(user=member, person=self.jane)
        self.client.force_login(member)
        response = self.client.get(reverse("admin_person_search"), {"q": "john"})
        self.assertNotEqual(response.status_code, 200)

    def test_wedding_form_no_longer_lists_everyone(self):
        page = self.client.get(reverse("admin_wedding_create"))
        self.assertContains(page, 'class="person-search')
        self.assertNotContains(page, "John Habimana")


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class WeddingFormNewSlotTests(TestCase):
    """Recording a wedding can create its slot on the spot, under the same rules as the Scheduling page."""

    def setUp(self):
        self.client.force_login(User.objects.create_user(username="office", password="pw", is_staff=True))
        self.officiant = Officiant.objects.create(first_name="Paul", last_name="Officiant", title="Pastor")
        self.groom = Person.objects.create(first_name="Gabriel", last_name="Couple", gender="Male",
                                           date_of_birth=date(1990, 1, 1), is_member=True)
        self.bride = Person.objects.create(first_name="Bella", last_name="Couple", gender="Female",
                                           date_of_birth=date(1991, 1, 1), is_member=True)
        self.day = timezone.localdate() + timedelta(days=30)

    def _post(self, **overrides):
        from django.core.files.uploadedfile import SimpleUploadedFile

        data = {
            "groom_person_id": str(self.groom.id), "bride_person_id": str(self.bride.id),
            "officiant_id": str(self.officiant.id), "available_slot": "new",
            "new_slot_date": self.day.isoformat(), "new_slot_time": "14:00",
            "groom_health_document": SimpleUploadedFile("g.pdf", b"%PDF-1.4 test", content_type="application/pdf"),
            "bride_health_document": SimpleUploadedFile("b.pdf", b"%PDF-1.4 test", content_type="application/pdf"),
        }
        data.update(overrides)
        return self.client.post(reverse("admin_wedding_create"), data, follow=True)

    def _slots(self):
        return AvailableSlot.objects.filter(activity_type=AvailableSlot.ACTIVITY_WEDDING)

    def test_form_offers_to_create_a_slot(self):
        page = self.client.get(reverse("admin_wedding_create"))
        self.assertContains(page, "+ Create a new slot")
        self.assertContains(page, 'name="new_slot_date"')

    def test_new_slot_is_created_and_booked(self):
        self._post()
        wedding = Wedding.objects.get()
        slot = self._slots().get()
        self.assertEqual(wedding.available_slot, slot)
        self.assertFalse(slot.is_available)
        self.assertEqual((wedding.wedding_date, wedding.wedding_time.strftime("%H:%M")), (self.day, "14:00"))

    def test_health_documents_can_come_later(self):
        self._post(groom_health_document="", bride_health_document="")
        wedding = Wedding.objects.get()
        self.assertFalse(wedding.groom_health_document)
        self.assertFalse(wedding.bride_health_document)

    def test_groom_is_always_male_and_bride_always_female(self):
        page = self.client.get(reverse("admin_wedding_create")).content.decode()
        self.assertIn('<select name="groom_gender" class="wf-select"><option value="Male" selected>Male</option></select>', page)
        self.assertIn('<select name="bride_gender" class="wf-select"><option value="Female" selected>Female</option></select>', page)
        # A new groom and bride typed in by hand get the right gender even if the form is tampered with.
        self._post(groom_person_id="", bride_person_id="",
                   groom_first_name="New", groom_last_name="Groom", groom_gender="Female", groom_date_of_birth="1992-03-01",
                   bride_first_name="New", bride_last_name="Bride", bride_gender="Male", bride_date_of_birth="1993-04-01",
                   groom_church_name="Hope Church", bride_church_name="Hope Church")
        wedding = Wedding.objects.get()
        self.assertEqual((wedding.groom.gender, wedding.bride.gender), ("Male", "Female"))

    def test_an_open_slot_at_the_same_time_is_reused(self):
        from datetime import time as dtime

        existing = AvailableSlot.objects.create(activity_type=AvailableSlot.ACTIVITY_WEDDING, date=self.day, time=dtime(14, 0))
        self._post()
        self.assertEqual(self._slots().count(), 1)
        self.assertEqual(Wedding.objects.get().available_slot, existing)

    def test_rules_past_blackout_and_booked(self):
        from datetime import time as dtime

        response = self._post(new_slot_date=(timezone.localdate() - timedelta(days=1)).isoformat())
        self.assertContains(response, "cannot be in the past")
        BlackoutDate.objects.create(date=self.day, reason="Church conference", activity_type=BlackoutDate.ACTIVITY_ALL)
        response = self._post()
        self.assertContains(response, "Church conference")
        other_day = self.day + timedelta(days=1)
        AvailableSlot.objects.create(activity_type=AvailableSlot.ACTIVITY_WEDDING, date=other_day, time=dtime(14, 0),
                                     is_available=False)
        response = self._post(new_slot_date=other_day.isoformat())
        self.assertContains(response, "already booked")
        response = self._post(new_slot_time="")
        self.assertContains(response, "time")
        self.assertFalse(Wedding.objects.exists())

    def test_a_failed_form_leaves_no_stray_slot(self):
        self._post(officiant_id="")
        self.assertFalse(Wedding.objects.exists())
        self.assertFalse(self._slots().exists())


class KidSearchTests(TestCase):
    """The dedication form finds an existing child by typing, instead of listing every kid."""

    def setUp(self):
        self.client.force_login(User.objects.create_user(username="office", password="pw", is_staff=True))
        today = timezone.localdate()
        self.baby = Person.objects.create(first_name="Keza", last_name="Uwase", gender="Female",
                                          date_of_birth=today - timedelta(days=300), is_child_profile=True)
        self.older = Person.objects.create(first_name="Kevin", last_name="Uwase", gender="Male",
                                           date_of_birth=today.replace(year=today.year - 7), is_child_profile=True)
        self.adult = Person.objects.create(first_name="Kelly", last_name="Uwase", gender="Female",
                                           date_of_birth=date(1990, 1, 1))

    def _search(self, q):
        return self.client.get(reverse("admin_person_search"), {"q": q, "purpose": "dedication"}).json()["results"]

    def test_only_children_are_found_with_age_hints(self):
        results = {r["name"]: r for r in self._search("uwase")}
        self.assertEqual(set(results), {"Keza Uwase", "Kevin Uwase"})
        self.assertIn("older than", results["Kevin Uwase"]["warning"])
        self.assertEqual(results["Keza Uwase"]["warning"], "")

    def test_child_already_in_a_dedication_is_flagged(self):
        BabyDedication.objects.create(child=self.baby, mother=self.adult, single_parent_reason="Single mother",
                                      status=SacramentStatus.PENDING)
        keza = next(r for r in self._search("keza") if r["name"] == "Keza Uwase")
        self.assertIn("dedication already in progress", keza["warning"])

    def test_form_uses_the_search_and_keeps_the_choice_after_an_error(self):
        page = self.client.get(reverse("admin_dedication_create"))
        self.assertContains(page, 'id="child_search"')
        self.assertNotContains(page, "Keza Uwase")
        response = self.client.post(reverse("admin_dedication_create"), {
            "child_mode": "existing", "child_id": str(self.baby.id), "scripture_reference": "",
        })
        self.assertContains(response, 'data-initial-name="Keza Uwase"')
        self.assertContains(response, f'value="{self.baby.id}"')


class DedicationParentsTests(TestCase):
    """Parents on the dedication form are found by typing, or added when they are not in the system yet."""

    def setUp(self):
        self.client.force_login(User.objects.create_user(username="office", password="pw", is_staff=True))
        today = timezone.localdate()
        self.baby = Person.objects.create(first_name="Ineza", last_name="Mugabo", gender="Female",
                                          date_of_birth=today - timedelta(days=200), is_child_profile=True)
        self.dad = Person.objects.create(first_name="Eric", last_name="Mugabo", gender="Male", date_of_birth=date(1988, 5, 1))
        self.aunt = Person.objects.create(first_name="Erica", last_name="Mugabo", gender="Female", date_of_birth=date(1990, 2, 2))

    def _post(self, **extra):
        data = {"child_mode": "existing", "child_id": str(self.baby.id),
                "scripture_reference": "Psalm 127:3", "scripture_text": "Children are a heritage from the Lord."}
        data.update(extra)
        return self.client.post(reverse("admin_dedication_create"), data)

    def test_parent_search_keeps_to_the_right_gender_and_adults(self):
        found = self.client.get(reverse("admin_person_search"),
                                {"q": "mugabo", "purpose": "parent", "gender": "Male"}).json()["results"]
        self.assertEqual([r["name"] for r in found], ["Eric Mugabo"])

    def test_form_has_parent_searches_not_lists(self):
        page = self.client.get(reverse("admin_dedication_create"))
        self.assertContains(page, 'id="father_search"')
        self.assertContains(page, 'id="mother_search"')
        self.assertNotContains(page, "Erica Mugabo")

    def test_existing_father_and_new_mother(self):
        response = self._post(father_id=str(self.dad.id), mother_mode="new", mother_first_name="Grace",
                              mother_last_name="Uwimana", mother_date_of_birth="1992-03-04", mother_phone="0788000111")
        dedication = BabyDedication.objects.get(child=self.baby)
        self.assertRedirects(response, reverse("admin_dedication_review", args=[dedication.id]))
        self.assertEqual(dedication.father, self.dad)
        mother = dedication.mother
        self.assertEqual((mother.first_name, mother.gender, mother.phone, mother.is_member, mother.is_child_profile),
                         ("Grace", "Female", "0788000111", False, False))

    def test_new_single_parent_needs_name_and_birth_date(self):
        response = self._post(father_mode="new", father_first_name="Paul", single_parent_reason="Mother deceased")
        self.assertContains(response, "For a new father, enter first name, last name, date of birth and phone number.")
        self.assertFalse(BabyDedication.objects.exists())
        self.assertFalse(Person.objects.filter(first_name="Paul").exists())
        self.assertContains(response, 'value="Paul"')

    def test_new_parent_needs_a_phone_but_not_an_email(self):
        response = self._post(father_mode="new", father_first_name="Paul", father_last_name="Kayitare",
                              father_date_of_birth="1985-01-01", single_parent_reason="Mother deceased")
        self.assertContains(response, "date of birth and phone number")
        self.assertFalse(Person.objects.filter(last_name="Kayitare").exists())
        self._post(father_mode="new", father_first_name="Paul", father_last_name="Kayitare",
                   father_date_of_birth="1985-01-01", father_phone="0788555444", single_parent_reason="Mother deceased")
        father = BabyDedication.objects.get(child=self.baby).father
        self.assertEqual((father.phone, father.email), ("0788555444", ""))

    def test_new_parent_already_in_the_system_is_refused(self):
        response = self._post(father_mode="new", father_first_name="eric", father_last_name="MUGABO",
                              father_date_of_birth="1988-05-01", father_phone="0788555222",
                              single_parent_reason="Mother deceased")
        self.assertContains(response, "is already in the system")
        self.assertEqual(Person.objects.filter(first_name__iexact="eric").count(), 1)

    def test_chosen_parent_is_kept_after_an_error(self):
        response = self._post(father_id=str(self.dad.id), scripture_text="")
        self.assertContains(response, 'data-initial-name="Eric Mugabo"')
        self.assertFalse(BabyDedication.objects.exists())

    def test_failed_save_leaves_no_new_parent_behind(self):
        response = self._post(father_mode="new", father_first_name="Paul", father_last_name="Mugabo",
                              father_date_of_birth="1985-01-01", father_phone="0788555333", single_parent_reason="")
        self.assertContains(response, "Only one parent is named")
        self.assertFalse(Person.objects.filter(first_name="Paul").exists())


class UserAccountDeleteTests(TestCase):
    """Deleting a login from Users Management removes only the login, with a reason and a copy kept."""

    def setUp(self):
        self.root = User.objects.create_superuser(username="root", password="pw", email="root@example.com")
        self.staff = User.objects.create_user(username="office", password="pw", is_staff=True)
        self.person = Person.objects.create(first_name="Agape", last_name="Nshuti", gender="Male",
                                            date_of_birth=date(1995, 1, 1), is_member=True)
        self.member = User.objects.create_user(username="agape", password="pw", email="agape@example.com")
        MemberAccount.objects.create(user=self.member, person=self.person)
        MemberNotification.objects.create(user=self.member, message="Hello")
        self.pastor_user = User.objects.create_user(username="sam", password="pw", email="sam@example.com")
        self.officiant = Officiant.objects.create(title="Pst.", first_name="Samuel", last_name="Kwizera", user=self.pastor_user)

    def _delete(self, user, **extra):
        data = {"action": "delete", "reason": "Duplicate account"}
        data.update(extra)
        return self.client.post(reverse("admin_user_delete", args=[user.id]), data)

    def test_list_has_actions_dropdown_with_delete(self):
        self.client.force_login(self.root)
        page = self.client.get(reverse("admin_user_list"))
        self.assertContains(page, "dropdown-menu")
        self.assertContains(page, reverse("admin_user_delete", args=[self.member.id]))
        self.assertNotContains(page, reverse("admin_user_delete", args=[self.root.id]))

    def test_review_page_explains_what_stays(self):
        self.client.force_login(self.root)
        page = self.client.get(reverse("admin_user_delete", args=[self.member.id]))
        self.assertContains(page, "Member record of Agape Nshuti")
        self.assertContains(page, "1 notification")

    def test_deleting_a_member_login_keeps_the_member(self):
        self.client.force_login(self.root)
        response = self._delete(self.member)
        self.assertRedirects(response, reverse("admin_user_list"))
        self.assertFalse(User.objects.filter(username="agape").exists())
        self.assertTrue(Person.objects.filter(id=self.person.id).exists())
        self.assertFalse(MemberAccount.objects.exists())
        record = DeletedRecord.objects.get(record_type="User account")
        self.assertEqual(record.snapshot["fields"]["username"], "agape")
        self.assertNotIn("password", record.snapshot["fields"])

    def test_deleting_a_pastor_login_keeps_the_officiant(self):
        self.client.force_login(self.root)
        self._delete(self.pastor_user)
        self.officiant.refresh_from_db()
        self.assertIsNone(self.officiant.user)
        self.assertEqual(self.officiant.name, "Samuel Kwizera")

    def test_reason_is_required(self):
        self.client.force_login(self.root)
        self._delete(self.member, reason="")
        self._delete(self.member, reason="dup")
        self.assertTrue(User.objects.filter(username="agape").exists())

    def test_staff_delete_member_logins_but_cannot_open_admin_accounts(self):
        self.client.force_login(self.staff)
        self._delete(self.member)
        self.assertFalse(User.objects.filter(username="agape").exists())
        self.assertTrue(Person.objects.filter(id=self.person.id).exists())
        response = self.client.get(reverse("admin_user_delete", args=[self.root.id]))
        self.assertRedirects(response, reverse("admin_user_list"))

    def test_nobody_deletes_their_own_account(self):
        self.client.force_login(self.root)
        response = self._delete(self.root)
        self.assertRedirects(response, reverse("admin_user_list"))
        self.assertTrue(User.objects.filter(username="root").exists())

    def test_deactivate_instead(self):
        self.client.force_login(self.root)
        self.client.post(reverse("admin_user_delete", args=[self.member.id]), {"action": "deactivate"})
        self.member.refresh_from_db(); self.person.refresh_from_db()
        self.assertFalse(self.member.is_active)
        self.assertFalse(self.person.is_active)


class BaptismFormSearchTests(TestCase):
    """The Register Baptism form finds people by typing, and adds someone new without losing what was typed."""

    def setUp(self):
        self.client.force_login(User.objects.create_user(username="office", password="pw", is_staff=True))
        self.ruth = Person.objects.create(first_name="Ruth", last_name="Ingabire", gender="Female",
                                          date_of_birth=date(1999, 4, 4), is_member=True)
        self.kid = Person.objects.create(first_name="Ruthie", last_name="Ingabire", gender="Female",
                                         date_of_birth=date(2012, 1, 1), is_child_profile=True)
        self.url = reverse("admin_baptism_create")

    def test_search_includes_children_and_flags_an_existing_baptism(self):
        Baptism.objects.create(person=self.ruth, status=SacramentStatus.PENDING)
        found = {r["name"]: r for r in self.client.get(
            reverse("admin_person_search"), {"q": "ingabire", "purpose": "baptism"}).json()["results"]}
        self.assertEqual(set(found), {"Ruth Ingabire", "Ruthie Ingabire"})
        self.assertIn("already has a baptism record", found["Ruth Ingabire"]["warning"])
        self.assertEqual(found["Ruthie Ingabire"]["warning"], "")

    def test_form_has_search_not_a_list(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'id="person_search"')
        self.assertNotContains(page, "Ruth Ingabire")

    def test_register_an_existing_person(self):
        response = self.client.post(self.url, {"person_id": str(self.ruth.id), "admin_comment": "Walk-in"})
        self.assertRedirects(response, reverse("admin_baptism_list"))
        self.assertTrue(Baptism.objects.filter(person=self.ruth, status=SacramentStatus.PENDING).exists())

    def test_register_someone_new(self):
        self.client.post(self.url, {"first_name": "Jean", "last_name": "Habimana", "gender": "Male",
                                    "date_of_birth": "2000-06-01", "phone": "0788123456"})
        baptism = Baptism.objects.get(person__first_name="Jean")
        self.assertFalse(baptism.person.is_member)

    def test_existing_baptism_is_refused_and_choice_kept(self):
        Baptism.objects.create(person=self.ruth, status=SacramentStatus.PENDING)
        response = self.client.post(self.url, {"person_id": str(self.ruth.id)})
        self.assertContains(response, "already has a baptism record")
        self.assertContains(response, 'data-initial-name="Ruth Ingabire"')
        self.assertEqual(Baptism.objects.count(), 1)

    def test_new_person_already_in_the_system_is_refused(self):
        response = self.client.post(self.url, {"first_name": "ruth", "last_name": "INGABIRE", "gender": "Female",
                                               "date_of_birth": "1999-04-04"})
        self.assertContains(response, "is already in the system")
        self.assertEqual(Person.objects.filter(first_name__iexact="ruth").count(), 1)

    def test_typed_details_are_kept_after_an_error(self):
        response = self.client.post(self.url, {"first_name": "Jean", "last_name": "Habimana", "gender": "Male",
                                               "date_of_birth": "", "phone": "0788123456"})
        self.assertContains(response, 'value="Habimana"')
        self.assertContains(response, 'value="Male" selected')
        self.assertFalse(Person.objects.filter(first_name="Jean").exists())


class ServiceAgeRulesTests(TestCase):
    """Dedication is for children 4 and younger; baptism is for people 12 and older."""

    def setUp(self):
        self.staff = User.objects.create_user(username="office", password="pw", is_staff=True)
        self.client.force_login(self.staff)
        self.today = timezone.localdate()

    def _born_years_ago(self, years, days=0):
        return self.today.replace(year=self.today.year - years) - timedelta(days=days)

    def test_dedication_limit_is_four(self):
        self.assertEqual(BabyDedication.MAX_CHILD_AGE, 4)
        dad = Person.objects.create(first_name="Eric", last_name="Kayitare", gender="Male", date_of_birth=date(1985, 1, 1))
        for first, born, ok in (("Four", self._born_years_ago(4, days=10), True), ("Five", self._born_years_ago(5), False)):
            kid = Person.objects.create(first_name=first, last_name="Kayitare", gender="Male",
                                        date_of_birth=born, is_child_profile=True)
            response = self.client.post(reverse("admin_dedication_create"), {
                "child_mode": "existing", "child_id": str(kid.id), "father_id": str(dad.id),
                "single_parent_reason": "Mother deceased", "scripture_reference": "Psalm 127:3", "scripture_text": "Heritage",
            })
            self.assertEqual(BabyDedication.objects.filter(child=kid).exists(), ok, first)
            if not ok:
                self.assertContains(response, "4 years old or younger")

    def test_walk_in_baptism_needs_twelve(self):
        young = Person.objects.create(first_name="Young", last_name="One", gender="Male",
                                      date_of_birth=self._born_years_ago(12) + timedelta(days=1))
        old = Person.objects.create(first_name="Old", last_name="Enough", gender="Male", date_of_birth=self._born_years_ago(12))
        response = self.client.post(reverse("admin_baptism_create"), {"person_id": str(young.id)})
        self.assertContains(response, "Baptism is for people 12 years old or older")
        self.client.post(reverse("admin_baptism_create"), {"person_id": str(old.id)})
        self.assertEqual(list(Baptism.objects.values_list("person__first_name", flat=True)), ["Old"])

    def test_new_walk_in_under_twelve_is_refused(self):
        response = self.client.post(reverse("admin_baptism_create"), {
            "first_name": "Kid", "last_name": "Mugisha", "gender": "Male",
            "date_of_birth": self._born_years_ago(8).isoformat()})
        self.assertContains(response, "is 8 years old today")
        self.assertFalse(Person.objects.filter(first_name="Kid").exists())

    def test_member_under_twelve_cannot_request(self):
        person = Person.objects.create(first_name="Teen", last_name="Member", gender="Female",
                                       date_of_birth=self._born_years_ago(11), is_member=True)
        user = User.objects.create_user(username="teen", password="pw")
        MemberAccount.objects.create(user=user, person=person)
        self.client.force_login(user)
        page = self.client.get(reverse("member_baptism_request"))
        self.assertContains(page, "Baptism is for people 12 and older")
        self.assertNotContains(page, "Submit Request")
        self.client.post(reverse("member_baptism_request"))
        self.assertFalse(Baptism.objects.exists())

    def test_older_record_under_twelve_cannot_be_approved(self):
        child = Person.objects.create(first_name="Baby", last_name="Old", gender="Male", date_of_birth=self._born_years_ago(1))
        baptism = Baptism.objects.create(person=child, status=SacramentStatus.PENDING, preparation_completed=True)
        response = self.client.post(reverse("admin_baptism_review", args=[baptism.id]), {"action": "approve"}, follow=True)
        self.assertContains(response, "Baptism is for people 12 years old or older")
        baptism.refresh_from_db()
        self.assertEqual(baptism.status, SacramentStatus.PENDING)


class StaffDeleteMistakesTests(TestCase):
    """Church staff can delete a baptism, dedication or wedding that is not completed, e.g. entered by mistake."""

    def setUp(self):
        self.staff = User.objects.create_user(username="office", password="pw", is_staff=True)
        self.client.force_login(self.staff)
        self.person = Person.objects.create(first_name="Agape", last_name="Nshuti", gender="Male",
                                            date_of_birth=date(1995, 1, 1), is_member=True)
        self.member = User.objects.create_user(username="agape", password="pw")
        MemberAccount.objects.create(user=self.member, person=self.person)
        self.pastor_user = User.objects.create_user(username="sam", password="pw", email="sam@example.com")
        self.pastor = Officiant.objects.create(title="Pst.", first_name="Samuel", last_name="Kwizera", user=self.pastor_user)

    def _delete(self, kind, obj):
        return self.client.post(reverse("admin_delete_review", args=[kind, obj.id]),
                                {"action": "delete", "reason": "Entered by mistake"}, follow=True)

    def test_staff_deletes_a_scheduled_baptism_and_people_are_told(self):
        baptism = Baptism.objects.create(person=self.person, status=SacramentStatus.SCHEDULED,
                                         baptism_date=timezone.localdate() + timedelta(days=10), officiant_obj=self.pastor)
        page = self.client.get(reverse("admin_delete_review", args=["baptism", baptism.id]))
        self.assertContains(page, "Nothing is blocking this deletion")
        self.assertContains(page, "Pst. Samuel Kwizera (assigned pastor) is notified")
        self._delete("baptism", baptism)
        self.assertFalse(Baptism.objects.exists())
        self.assertTrue(DeletedRecord.objects.filter(record_type="Baptism", deleted_by=self.staff).exists())
        member_note = MemberNotification.objects.get(user=self.member)
        self.assertIn("was removed", member_note.message)
        self.assertIn("Entered by mistake", member_note.message)
        self.assertTrue(MemberNotification.objects.filter(user=self.pastor_user, message__contains="no longer takes place").exists())

    def test_staff_deletes_a_pending_dedication(self):
        child = Person.objects.create(first_name="Keza", last_name="Nshuti", gender="Female",
                                      date_of_birth=timezone.localdate() - timedelta(days=100), is_child_profile=True)
        dedication = BabyDedication.objects.create(child=child, father=self.person, single_parent_reason="Mother deceased",
                                                   status=SacramentStatus.PENDING)
        self._delete("dedication", dedication)
        self.assertFalse(BabyDedication.objects.exists())
        self.assertTrue(MemberNotification.objects.filter(user=self.member, message__contains="dedication").exists())

    def test_completed_records_stay_protected_for_staff(self):
        baptism = Baptism.objects.create(person=self.person, status=SacramentStatus.COMPLETED,
                                         baptism_date=timezone.localdate() - timedelta(days=3))
        page = self.client.get(reverse("admin_delete_review", args=["baptism", baptism.id]))
        self.assertContains(page, "permanent register entry")
        self.assertContains(page, "This record cannot be deleted yet")
        self.assertNotContains(page, "If you delete anyway")
        self.client.post(reverse("admin_delete_review", args=["baptism", baptism.id]),
                         {"action": "delete", "reason": "Entered by mistake", "override": "on"})
        self.assertTrue(Baptism.objects.filter(id=baptism.id).exists())

    def test_cancelled_record_is_deleted_without_notifications(self):
        baptism = Baptism.objects.create(person=self.person, status=SacramentStatus.CANCELLED)
        self._delete("baptism", baptism)
        self.assertFalse(Baptism.objects.exists())
        self.assertFalse(MemberNotification.objects.exists())

    def test_pending_wedding_request_has_a_delete_link(self):
        partner = Person.objects.create(first_name="Grace", last_name="Uwase", gender="Female", date_of_birth=date(1996, 1, 1))
        wrequest = WeddingRequest.objects.create(submitter=self.person, partner=partner, submitter_role="groom",
                                                 status=SacramentStatus.PENDING)
        page = self.client.get(reverse("admin_wedding_request_review", args=[wrequest.id]))
        self.assertContains(page, reverse("admin_delete_review", args=["wedding-request", wrequest.id]))
        self._delete("wedding-request", wrequest)
        self.assertFalse(WeddingRequest.objects.exists())


class ApproveButtonsTests(TestCase):
    """Approve stays visible on pending baptisms and dedications, and explains when it cannot be used."""

    def setUp(self):
        self.client.force_login(User.objects.create_user(username="office", password="pw", is_staff=True))
        self.adult = Person.objects.create(first_name="Ruth", last_name="Ingabire", gender="Female", date_of_birth=date(1999, 4, 4))

    def test_baptism_approve_with_preparation_ticked_beside_it(self):
        baptism = Baptism.objects.create(person=self.adult, status=SacramentStatus.PENDING)
        page = self.client.get(reverse("admin_baptism_review", args=[baptism.id]))
        self.assertContains(page, 'value="approve"')
        self.assertContains(page, 'id="approvePrep"')
        self.client.post(reverse("admin_baptism_review", args=[baptism.id]), {"action": "approve", "preparation_completed": "on"})
        baptism.refresh_from_db()
        self.assertEqual(baptism.status, SacramentStatus.APPROVED)
        self.assertTrue(baptism.preparation_completed)

    def test_baptism_approve_without_preparation_is_refused(self):
        baptism = Baptism.objects.create(person=self.adult, status=SacramentStatus.PENDING)
        self.client.post(reverse("admin_baptism_review", args=[baptism.id]), {"action": "approve"})
        baptism.refresh_from_db()
        self.assertEqual(baptism.status, SacramentStatus.PENDING)

    def test_baptism_under_twelve_shows_why(self):
        young = Person.objects.create(first_name="Samy", last_name="K", gender="Male", date_of_birth=timezone.localdate() - timedelta(days=60))
        baptism = Baptism.objects.create(person=young, status=SacramentStatus.PENDING)
        page = self.client.get(reverse("admin_baptism_review", args=[baptism.id]))
        self.assertContains(page, "Cannot approve: Baptism is for people 12 years old or older")

    def test_dedication_approve_shown_or_explained(self):
        dad = Person.objects.create(first_name="Eric", last_name="M", gender="Male", date_of_birth=date(1985, 1, 1))
        baby = Person.objects.create(first_name="Keza", last_name="M", gender="Female",
                                     date_of_birth=timezone.localdate() - timedelta(days=100), is_child_profile=True)
        old = Person.objects.create(first_name="Kevin", last_name="M", gender="Male",
                                    date_of_birth=timezone.localdate().replace(year=timezone.localdate().year - 6), is_child_profile=True)
        ok = BabyDedication.objects.create(child=baby, father=dad, single_parent_reason="Mother deceased", status=SacramentStatus.PENDING)
        too_old = BabyDedication.objects.create(child=old, father=dad, single_parent_reason="Mother deceased", status=SacramentStatus.PENDING)
        self.assertContains(self.client.get(reverse("admin_dedication_review", args=[ok.id])), 'value="approve"')
        page = self.client.get(reverse("admin_dedication_review", args=[too_old.id]))
        self.assertNotContains(page, 'value="approve"')
        self.assertContains(page, "Cannot approve: Children are dedicated at 4 years old or younger")


class DeletedWeddingDisappearsTests(TestCase):
    """Deleting a wedding also removes the member's request behind it, so the couple's portal no longer shows it."""

    def setUp(self):
        self.root = User.objects.create_superuser(username="root", password="pw", email="root@example.com")
        self.groom = Person.objects.create(first_name="Gisa", last_name="Tresor", gender="Male", date_of_birth=date(1990, 1, 1), is_member=True)
        self.bride = Person.objects.create(first_name="Ineza", last_name="Ora", gender="Female", date_of_birth=date(1992, 1, 1), is_member=True)
        self.bride_user = User.objects.create_user(username="ineza", password="pw")
        MemberAccount.objects.create(user=self.bride_user, person=self.bride)
        self.wrequest = WeddingRequest.objects.create(submitter=self.bride, partner=self.groom, submitter_role="bride",
                                                      status=SacramentStatus.APPROVED)
        self.wedding = Wedding.objects.create(groom=self.groom, bride=self.bride, wedding_request=self.wrequest,
                                              status=SacramentStatus.APPROVED)

    def test_request_goes_with_the_wedding(self):
        self.client.force_login(self.root)
        page = self.client.get(reverse("admin_delete_review", args=["wedding", self.wedding.id]))
        self.assertContains(page, "wedding request that led to it")
        self.client.post(reverse("admin_delete_review", args=["wedding", self.wedding.id]),
                         {"action": "delete", "reason": "Entered by mistake"})
        self.assertFalse(Wedding.objects.exists())
        self.assertFalse(WeddingRequest.objects.exists())
        self.assertEqual(set(DeletedRecord.objects.values_list("record_type", flat=True)), {"Wedding", "Wedding request"})
        self.client.force_login(self.bride_user)
        self.assertEqual(self.client.get(reverse("member_wedding_status", args=[self.wrequest.id])).status_code, 404)
        self.assertNotContains(self.client.get(reverse("member_dashboard")), "Approved")
        self.assertTrue(MemberNotification.objects.filter(user=self.bride_user, message__contains="Entered by mistake").exists())



class RegisterNumberNeverReusedTests(TestCase):
    """A register number, once issued, is never given to another record, even after its record is deleted."""

    def setUp(self):
        self.root = User.objects.create_superuser(username="root", password="pw", email="root@example.com")
        self.year = timezone.localdate().year

    def _person(self, first, gender="Male", born=date(1990, 1, 1), child=False):
        return Person.objects.create(first_name=first, last_name="Test", gender=gender, date_of_birth=born,
                                     is_child_profile=child)

    def _wedding(self, groom, bride):
        wedding = Wedding.objects.create(groom=groom, bride=bride, status=SacramentStatus.SCHEDULED,
                                         wedding_date=timezone.localdate())
        wedding.status = SacramentStatus.MARRIED
        wedding.save()
        return wedding

    def _override_delete(self, kind, obj):
        report = deletion.build_report(kind, obj)
        deletion.perform_deletion(report, self.root, "Test cleanup", override=True,
                                  marital_choices={str(item["person"].id): "Single" for item in report.spouses})

    def test_deleting_the_latest_marriage_does_not_free_its_number(self):
        first = self._wedding(self._person("A"), self._person("B", "Female"))
        self.assertEqual(first.register_number, f"MAR-{self.year}-0001")
        self._override_delete("wedding", first)
        second = self._wedding(self._person("C"), self._person("D", "Female"))
        self.assertEqual(second.register_number, f"MAR-{self.year}-0002")

    def test_baptism_and_dedication_numbers_are_not_reused(self):
        baptism = Baptism.objects.create(person=self._person("E"), status=SacramentStatus.SCHEDULED,
                                         baptism_date=timezone.localdate())
        baptism.status = SacramentStatus.COMPLETED
        baptism.save()
        self.assertEqual(baptism.register_number, f"BAP-{self.year}-0001")
        self._override_delete("baptism", baptism)
        again = Baptism.objects.create(person=self._person("F"), status=SacramentStatus.SCHEDULED,
                                       baptism_date=timezone.localdate())
        again.status = SacramentStatus.COMPLETED
        again.save()
        self.assertEqual(again.register_number, f"BAP-{self.year}-0002")

        mother = self._person("G", "Female")
        child = self._person("H", born=timezone.localdate() - timedelta(days=200), child=True)
        dedication = BabyDedication.objects.create(child=child, mother=mother, single_parent_reason="Single mother",
                                                   status=SacramentStatus.SCHEDULED, dedication_date=timezone.localdate())
        dedication.status = SacramentStatus.COMPLETED
        dedication.save()
        self.assertEqual(dedication.register_number, f"DED-{self.year}-0001")
        self._override_delete("dedication", dedication)
        child2 = self._person("I", born=timezone.localdate() - timedelta(days=100), child=True)
        dedication2 = BabyDedication.objects.create(child=child2, mother=mother, single_parent_reason="Single mother",
                                                    status=SacramentStatus.SCHEDULED, dedication_date=timezone.localdate())
        dedication2.status = SacramentStatus.COMPLETED
        dedication2.save()
        self.assertEqual(dedication2.register_number, f"DED-{self.year}-0002")

    def test_counter_left_by_older_deletions_is_respected(self):
        RegisterCounter.objects.create(prefix=f"MAR-{self.year}-", last_number=3)
        wedding = self._wedding(self._person("J"), self._person("K", "Female"))
        self.assertEqual(wedding.register_number, f"MAR-{self.year}-0004")


class MarriageEndCertificateTests(TestCase):
    """Annulment revokes the marriage certificate; divorce keeps it valid with a note."""

    def setUp(self):
        self.client.force_login(User.objects.create_user(username="office", password="pw", is_staff=True))
        groom = Person.objects.create(first_name="Eric", last_name="M", gender="Male", date_of_birth=date(1988, 1, 1),
                                      marital_status="Married")
        bride = Person.objects.create(first_name="Grace", last_name="U", gender="Female", date_of_birth=date(1990, 1, 1),
                                      marital_status="Married")
        self.wedding = Wedding.objects.create(groom=groom, bride=bride, status=SacramentStatus.MARRIED,
                                              wedding_date=timezone.localdate() - timedelta(days=400))
        self.certificate = Certificate.objects.create(
            certificate_number="CHR-END-1", service_type=Certificate.WEDDING,
            content_type=ContentType.objects.get_for_model(Wedding), object_id=self.wedding.id,
            design_template="wedding_og", is_valid=True,
        )

    def _end(self, action):
        return self.client.post(reverse("admin_wedding_review", args=[self.wedding.id]),
                                {"action": action, "admin_comment": "Court case RC 123/2026"}, follow=True)

    def _verify(self):
        return self.client.get(reverse("verify_certificate", args=[self.certificate.certificate_number]))

    def test_annulment_revokes_the_certificate(self):
        self._end("mark_annulled")
        self.certificate.refresh_from_db()
        self.assertFalse(self.certificate.is_valid)
        self.assertIn("Marriage annulled on", self.certificate.revoked_reason)
        self.assertIn("Court case RC 123/2026", self.certificate.revoked_reason)
        page = self._verify()
        self.assertEqual(page.context["status"], "Revoked")
        self.assertTrue(ActivityLog.objects.filter(category=ActivityLog.CAT_CERTIFICATE, action="revoke").exists())

    def test_no_new_certificate_after_annulment(self):
        self._end("mark_annulled")
        self.client.post(reverse("admin_generate_wedding_certificate", args=[self.wedding.id]))
        self.assertEqual(Certificate.objects.filter(is_valid=True).count(), 0)
        self.assertEqual(Certificate.objects.count(), 1)

    def test_divorce_keeps_the_certificate_valid_with_a_note(self):
        self._end("mark_divorced")
        self.certificate.refresh_from_db()
        self.assertTrue(self.certificate.is_valid)
        page = self._verify()
        self.assertEqual(page.context["status"], "Valid")
        self.assertContains(page, "Marriage ended by divorce on")

    def test_older_certificate_of_an_annulled_marriage_never_verifies(self):
        Wedding.objects.filter(id=self.wedding.id).update(
            marriage_resolution=Wedding.RESOLUTION_ANNULLED, resolution_date=timezone.localdate())
        page = self._verify()
        self.assertEqual(page.context["status"], "Revoked")
        self.assertContains(page, "Marriage annulled on")


class ContactUniquenessTests(TestCase):
    """A phone number and an email address belong to one person in the whole system."""

    def setUp(self):
        self.admin = User.objects.create_user("office", password="pw-12345678", is_staff=True)
        self.client.force_login(self.admin)
        self.grace = Person.objects.create(first_name="Grace", last_name="Uwase", gender="Female",
                                           date_of_birth=date(1990, 1, 1), phone="0788 123 456",
                                           email="grace@example.com", is_member=True)

    def _member_post(self, **fields):
        data = {"first_name": "Eric", "last_name": "Mugisha", "gender": "Male", "date_of_birth": "1992-02-02",
                "marital_status": "Single", "phone": "", "email": ""}
        data.update(fields)
        return data

    def test_the_same_phone_in_another_format_is_refused(self):
        from base.services.contacts import phone_key

        self.assertEqual(phone_key("0788 123 456"), phone_key("+250 788-123-456"))
        response = self.client.post(reverse("admin_member_create"), self._member_post(phone="+250788123456"), follow=True)
        self.assertContains(response, "phone number is already used by someone else")
        self.assertFalse(Person.objects.filter(first_name="Eric").exists())

    def test_an_email_used_by_a_person_or_a_login_is_refused(self):
        response = self.client.post(reverse("admin_member_create"), self._member_post(email="GRACE@example.com"))
        self.assertContains(response, "email address is already used by someone else")
        User.objects.create_user("staffer", email="staff@example.com", password="pw-12345678")
        response = self.client.post(reverse("admin_member_create"), self._member_post(email="staff@example.com"))
        self.assertContains(response, "email address is already used by someone else")
        self.assertFalse(Person.objects.filter(first_name="Eric").exists())

    def test_a_person_keeps_their_own_phone_and_email_when_edited(self):
        response = self.client.post(reverse("admin_member_edit", args=[self.grace.id]), self._member_post(
            first_name="Grace", last_name="Uwase", gender="Female", phone="0788123456", email="grace@example.com",
            is_active="on"), follow=True)
        self.assertNotContains(response, "already used")
        self.grace.refresh_from_db()
        self.assertEqual(self.grace.phone, "0788123456")

    def test_a_member_login_shares_its_email_with_its_own_person_record(self):
        user = User.objects.create_user("grace", email="grace@example.com", password="pw-12345678")
        MemberAccount.objects.create(user=user, person=self.grace)
        self.client.force_login(user)
        response = self.client.post(reverse("member_profile"), {"action": "contact", "phone": "0788123456",
                                                                "email": "grace@example.com"}, follow=True)
        self.assertContains(response, "Contact information updated")

    def test_an_officiant_cannot_take_a_persons_phone(self):
        response = self.client.post(reverse("admin_officiant_create"), {
            "first_name": "Paul", "last_name": "Habimana", "phone": "250788123456"})
        self.assertContains(response, "phone number is already used by someone else")
        self.assertFalse(Officiant.objects.filter(last_name="Habimana").exists())

    def test_a_visitor_cannot_take_a_used_phone(self):
        response = self.client.post(reverse("admin_visitor_register"), {
            "first_name": "New", "last_name": "Visitor", "phone": "0788123456"})
        self.assertContains(response, "phone number is already used by someone else")
        self.assertFalse(Person.objects.filter(first_name="New").exists())

    def test_live_check_reports_a_used_value_but_not_the_owners_own(self):
        url = reverse("contact_check")
        data = self.client.get(url, {"phone": "+250 788 123 456"}).json()
        self.assertIn("already used", data["phone"])
        data = self.client.get(url, {"email": "grace@example.com", "owner": f"person:{self.grace.id}"}).json()
        self.assertEqual(data["email"], "")
        data = self.client.get(url, {"phone": "0799000000"}).json()
        self.assertEqual(data["phone"], "")
        self.client.logout()
        self.assertEqual(self.client.get(url, {"phone": "0788123456"}).status_code, 302)

    def test_forms_carry_the_live_check(self):
        response = self.client.get(reverse("admin_member_edit", args=[self.grace.id]))
        self.assertContains(response, reverse("contact_check"))
        self.assertContains(response, f'data-contact-owner="person:{self.grace.id}"')
