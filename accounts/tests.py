from urllib.parse import parse_qs, urlparse
from unittest.mock import patch
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from accounts.models import EmailCampaign, UserProfile
from tutors.models import Tutor
from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from unittest.mock import patch

from .account_emails import send_verification_email, send_welcome_email
from .models import UserProfile


class EmailVerificationGateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="unverified-student",
            email="student@example.com",
            password="pass12345",
        )
        self.profile = UserProfile.objects.create(
            user=self.user,
            role=UserProfile.ROLE_STUDENT,
            is_verified=False,
        )

    def test_unverified_user_is_redirected_from_dashboard_to_verify(self):
        self.client.login(username="unverified-student", password="pass12345")

        response = self.client.get(reverse("student_dashboard"))

        self.assertRedirects(
            response,
            f"{reverse('verify_account')}?next={reverse('student_dashboard')}",
            fetch_redirect_response=False,
        )

    def test_verified_user_can_access_dashboard(self):
        self.profile.is_verified = True
        self.profile.save(update_fields=["is_verified"])
        self.client.login(username="unverified-student", password="pass12345")

        response = self.client.get(reverse("student_dashboard"))

        self.assertEqual(response.status_code, 200)

    def test_admin_role_user_bypasses_email_verification_gate(self):
        admin_user = User.objects.create_user(
            username="role-admin",
            email="admin@example.com",
            password="pass12345",
        )
        UserProfile.objects.create(
            user=admin_user,
            role=UserProfile.ROLE_ADMIN,
            is_verified=False,
        )
        self.client.login(username="role-admin", password="pass12345")

        response = self.client.get(reverse("admin_dashboard"))

        self.assertNotEqual(response.status_code, 302)


@override_settings(
    ZEPTOMAIL_VERIFICATION_FROM_EMAIL="verification@myteacherconnect.org",
    ZEPTOMAIL_VERIFICATION_FROM_NAME="MyteacherConnect Verification",
    ZEPTOMAIL_WELCOME_FROM_EMAIL="welcome@myteacherconnect.org",
    ZEPTOMAIL_WELCOME_FROM_NAME="MyteacherConnect",
    ZEPTOMAIL_REPLY_TO_EMAIL="support@myteacherconnect.org",
    ZEPTOMAIL_REPLY_TO_NAME="MyteacherConnect Support",
)
class AccountEmailSenderTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="mail-user",
            email="mail-user@example.com",
            password="pass12345",
        )
        self.profile = UserProfile.objects.create(user=self.user)
        self.request = RequestFactory().get("/")
        self.request.user = self.user

    @patch("accounts.account_emails.send_transactional_email")
    def test_verification_email_uses_verification_sender(self, send_email):
        send_verification_email(self.request, self.profile)

        self.assertEqual(
            send_email.call_args.kwargs["from_email"],
            "verification@myteacherconnect.org",
        )
        self.assertEqual(
            send_email.call_args.kwargs["reply_to_email"],
            "support@myteacherconnect.org",
        )

    @patch("accounts.account_emails.send_transactional_email")
    def test_welcome_email_uses_welcome_sender(self, send_email):
        send_welcome_email(self.request, self.profile)

        self.assertEqual(
            send_email.call_args.kwargs["from_email"],
            "welcome@myteacherconnect.org",
        )
        self.assertEqual(
            send_email.call_args.kwargs["reply_to_email"],
            "support@myteacherconnect.org",
        )


@override_settings(GOOGLE_CLIENT_ID="id", GOOGLE_CLIENT_SECRET="secret")
class GoogleSignInTests(TestCase):
    def sign_in(self, email="new@example.com", verified=True, role="student", state=None):
        start = self.client.get(reverse("google_start"), {"role": role})
        real_state = parse_qs(urlparse(start["Location"]).query)["state"][0]
        account = {"email": email, "email_verified": verified, "given_name": "Ada", "family_name": "Obi"}
        with patch("accounts.google_auth._fetch_google_account", return_value=account):
            return self.client.get(reverse("google_callback"), {"code": "x", "state": state or real_state})

    def test_new_user_finishes_signup_and_is_verified(self):
        self.assertRedirects(self.sign_in(role="tutor"), reverse("google_complete"))
        with patch("accounts.google_auth.send_admin_new_tutor_notification"):
            response = self.client.post(reverse("google_complete"), {
                "role_selection": "tutor", "phonenumber": "08012345678", "agree_terms": "on",
            })
        self.assertRedirects(response, reverse("tutor_dashboard"), fetch_redirect_response=False)
        user = User.objects.get(email="new@example.com")
        self.assertTrue(user.profile.is_verified)
        self.assertFalse(user.has_usable_password())

    def test_terms_are_required(self):
        self.sign_in()
        self.client.post(reverse("google_complete"), {"role_selection": "student", "phonenumber": "08012345678"})
        self.assertFalse(User.objects.filter(email="new@example.com").exists())

    def test_wrong_state_and_unverified_email_are_refused(self):
        self.assertRedirects(self.sign_in(state="forged"), reverse("login"))
        self.assertRedirects(self.sign_in(verified=False), reverse("login"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_unverified_account_loses_its_password_when_google_proves_ownership(self):
        user = User.objects.create_user("squatter", "ada@example.com", "their-password")
        UserProfile.objects.create(user=user)
        self.sign_in(email="ada@example.com")
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    def test_admin_cannot_use_google(self):
        User.objects.create_superuser("boss", "boss@example.com", "pass12345")
        self.sign_in(email="boss@example.com")
        self.assertNotIn("_auth_user_id", self.client.session)


class TutorSearchTests(TestCase):
    def setUp(self):
        user = User.objects.create_user("ada", "ada@example.com", "pass12345", first_name="Ada", last_name="Okafor")
        profile = UserProfile.objects.create(user=user, role=UserProfile.ROLE_TUTOR)
        Tutor.objects.create(
            user=profile, location="Port Harcourt", verification_status="approved",
            profile_photo="https://example.com/a.jpg",
        )

    def test_suggestions_and_live_results(self):
        names = self.client.get(reverse("tutor_suggest"), {"q": "ada ok"}).json()["suggestions"]
        self.assertEqual(names[0]["label"], "Ada Okafor")
        places = self.client.get(reverse("tutor_suggest"), {"q": "port"}).json()["suggestions"]
        self.assertEqual(places[0]["type"], "location")

        partial = self.client.get(reverse("tutor_list"), {"q": "ada okafor"}, headers={"X-Requested-With": "XMLHttpRequest"})
        self.assertContains(partial, "1 tutor found")
        self.assertNotContains(partial, "<html")
        self.assertContains(self.client.get(reverse("tutor_list")), "tutor-search.js")


class AdminContactsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("boss", "boss@example.com", "pass12345")
        for username, role, phone in [("tina", "tutor", "08011111111"), ("sam", "student", "08022222222")]:
            user = User.objects.create_user(username, f"{username}@example.com", "pass12345", first_name=username.title())
            UserProfile.objects.create(user=user, role=role, phone_number=phone)
        self.client.force_login(self.admin)

    def test_export_holds_only_the_chosen_role(self):
        body = self.client.get(reverse("admin_export_contacts"), {"role": "tutor"}).content.decode("utf-8-sig")
        self.assertIn("tina@example.com", body)
        self.assertIn("\t08011111111", body)
        self.assertNotIn("sam@example.com", body)

    def test_pdf_and_phone_contact_downloads(self):
        pdf = self.client.get(reverse("admin_export_contacts"), {"role": "tutor", "format": "pdf"})
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        card = self.client.get(reverse("admin_export_contacts"), {"role": "tutor", "format": "vcf"}).content.decode()
        self.assertIn("TEL;TYPE=CELL:08011111111", card)
        self.assertNotIn("sam@example.com", card)

    def test_extra_addresses_are_added_once(self):
        self.client.post(reverse("admin_contacts"), {
            "audience": "tutor", "subject": "Hello", "message": "Hi", "action": "prepare",
            "extra": "Guest@Example.com, tina@example.com,\nguest@example.com",
        })
        emails = list(EmailCampaign.objects.get().deliveries.values_list("email", flat=True))
        self.assertEqual(emails.count("guest@example.com"), 1)
        self.assertEqual(emails.count("tina@example.com"), 1)

    def test_only_typed_addresses(self):
        self.client.post(reverse("admin_contacts"), {
            "audience": "extra", "subject": "Hello", "message": "Hi", "action": "prepare",
            "extra": "guest@example.com",
        })
        campaign = EmailCampaign.objects.get()
        self.assertEqual(list(campaign.deliveries.values_list("email", flat=True)), ["guest@example.com"])
        with patch("dashboard.contacts.send_transactional_email"):
            data = self.client.post(reverse("admin_send_campaign", args=[campaign.pk])).json()
        self.assertEqual(data["rows"][0]["status"], "sent")
        self.assertContains(self.client.get(reverse("admin_email_campaign", args=[campaign.pk])), "delivery-rows")

    def test_a_bad_address_stops_the_send(self):
        response = self.client.post(reverse("admin_contacts"), {
            "audience": "tutor", "subject": "Hello", "message": "Hi", "action": "prepare", "extra": "not-an-email",
        })
        self.assertContains(response, "not-an-email")
        self.assertFalse(EmailCampaign.objects.exists())

    def test_non_admins_are_kept_out(self):
        self.client.force_login(User.objects.get(username="sam"))
        for name in ("admin_contacts", "admin_export_contacts"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 302)

    def test_email_goes_once_to_each_person_in_the_group(self):
        self.client.post(reverse("admin_contacts"), {
            "audience": "tutor", "subject": "Hello", "message": "Hi {name}", "action": "prepare",
        })
        campaign = EmailCampaign.objects.get()
        with patch("dashboard.contacts.send_transactional_email") as send:
            for _ in range(2):
                self.client.post(reverse("admin_send_campaign", args=[campaign.pk]))
        self.assertEqual(campaign.deliveries.filter(status="sent").count(), campaign.deliveries.count())
        addresses = [call.kwargs["to_email"] for call in send.call_args_list]
        self.assertEqual(addresses.count("tina@example.com"), 1)
        self.assertNotIn("sam@example.com", addresses)
        tina = next(c.kwargs for c in send.call_args_list if c.kwargs["to_email"] == "tina@example.com")
        self.assertEqual(tina["text_body"], "Hi Tina")

    def test_first_name_tag_and_links_work(self):
        self.client.post(reverse("admin_contacts"), {
            "audience": "tutor", "subject": "Courses", "action": "prepare",
            "message": "Hello [First name],\nApply here: https://myteacherlearn.com/teach/",
        })
        with patch("dashboard.contacts.send_transactional_email") as send:
            self.client.post(reverse("admin_send_campaign", args=[EmailCampaign.objects.get().pk]))
        tina = next(c.kwargs for c in send.call_args_list if c.kwargs["to_email"] == "tina@example.com")
        self.assertIn("Hello Tina,", tina["text_body"])
        self.assertIn('href="https://myteacherlearn.com/teach/"', tina["html_body"])

    def test_a_provider_failure_is_recorded_not_hidden(self):
        self.client.post(reverse("admin_contacts"), {
            "audience": "student", "subject": "Hello", "message": "Hi", "action": "prepare",
        })
        campaign = EmailCampaign.objects.get()
        with patch("dashboard.contacts.send_transactional_email", side_effect=RuntimeError("down")):
            progress = self.client.post(reverse("admin_send_campaign", args=[campaign.pk])).json()
        self.assertEqual(progress["sent"], 0)
        self.assertGreater(progress["failed"], 0)

    def test_pages_load(self):
        self.assertContains(self.client.get(reverse("admin_contacts"), {"role": "tutor"}), "tina@example.com")
