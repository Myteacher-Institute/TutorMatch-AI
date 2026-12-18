import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserProfile
from bookings.models import Booking
from tutors.models import Tutor

from .models import Payment, PaystackSetting, PayoutInstallment
from .paystack import current_live
from .payouts import find_bank_code, process_payouts, reconcile_payout, retry_payout

SECRET = "sk_test_dummy"
LIVE_SECRET = "sk_live_dummy"
BANKS = [
    {"name": "Access Bank", "code": "044"},
    {"name": "Access Bank (Diamond)", "code": "063"},
    {"name": "Guaranty Trust Bank", "code": "058"},
    {"name": "OPay Digital Services Limited (OPay)", "code": "999992"},
    {"name": "United Bank For Africa", "code": "033"},
]


class FakeResponse:
    def __init__(self, data=None, status_code=200, ok=True, message=""):
        self.status_code = status_code
        self._body = {"status": ok, "data": data, "message": message}

    def json(self):
        return self._body


class FakePaystack:
    """Stands in for requests.request and remembers every call."""

    def __init__(self, **overrides):
        self.calls = []
        self.routes = {
            "/bank/resolve": FakeResponse({"account_name": "ADA TUTOR OKAFOR"}),
            "/bank": FakeResponse(BANKS),
            "/transferrecipient": FakeResponse({"recipient_code": "RCP_1"}),
            "/transfer": FakeResponse({"status": "pending", "transfer_code": "TRF_1"}),
            "/refund": FakeResponse({}),
        }
        self.routes.update(overrides)

    def __call__(self, method, url, **kwargs):
        path = url.replace("https://api.paystack.co", "")
        self.calls.append((method, path, kwargs))
        for prefix in sorted(self.routes, key=len, reverse=True):
            if path == prefix or path.startswith(prefix + "/"):
                result = self.routes[prefix]
                if isinstance(result, Exception):
                    raise result
                return result
        raise AssertionError(f"Unexpected call to {path}")

    def count(self, path):
        return sum(1 for _, called, _ in self.calls if called == path)


@override_settings(
    PAYSTACK_MODE="test",
    PAYSTACK_TEST_SECRET_KEY=SECRET,
    PAYSTACK_LIVE_SECRET_KEY=LIVE_SECRET,
    PAYSTACK_AUTO_TRANSFERS=True,
    PAYOUT_AUTO_RELEASE_GRACE_DAYS=4,
)
class PaystackTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.student_user = User.objects.create_user("student", "student@example.com", "pass12345")
        self.student = UserProfile.objects.create(
            user=self.student_user, role=UserProfile.ROLE_STUDENT, is_verified=True
        )
        tutor_user = User.objects.create_user("tutor", "tutor@example.com", "pass12345")
        tutor_profile = UserProfile.objects.create(user=tutor_user, role=UserProfile.ROLE_TUTOR, is_verified=True)
        self.tutor = Tutor.objects.create(
            user=tutor_profile,
            online_class_fee=Decimal("10000"),
            verification_status="approved",
            bank_name="GTBank (Guaranty Trust Bank)",
            account_name="Ada Okafor",
            account_number="0123456789",
        )
        self.booking = Booking.objects.create(
            student=self.student,
            tutor=self.tutor,
            booking_date=timezone.localdate(),
            lesson_time=timezone.now().time(),
            duration_value=1,
            duration_unit="weeks",
            rate_amount=Decimal("10000"),
            rate_period="weekly",
            class_type="online",
            amount=Decimal("10000"),
        )
        patcher = patch("payments.views.send_payment_success_email")
        patcher.start()
        self.addCleanup(patcher.stop)

    def transaction(self, *, amount=1000000, wallet="0", reference=None, state="success"):
        return {
            "id": 555,
            "status": state,
            "currency": "NGN",
            "amount": amount,
            "reference": reference or f"BOOKING-{self.booking.id}-1",
            "metadata": {"booking_id": self.booking.id, "wallet_amount": wallet},
        }

    def paid_installment(self, gateway="paystack"):
        payment = Payment.objects.create(
            booking=self.booking,
            amount=self.booking.amount,
            payment_status="paid",
            gateway=gateway,
            livemode=False,
            gateway_reference=f"BOOKING-{self.booking.id}-1",
        )
        return PayoutInstallment.objects.create(
            payment=payment,
            booking=self.booking,
            week_number=1,
            period_start=timezone.localdate() - timedelta(days=40),
            period_end=timezone.localdate() - timedelta(days=10),
            amount=Decimal("10000"),
            commission=Decimal("2000"),
            tutor_payout=Decimal("8000"),
            status=PayoutInstallment.STATUS_AWAITING_STUDENT,
            auto_release_at=timezone.now() - timedelta(days=10),
        )

    def release(self, installment, fake):
        with patch("payments.paystack.requests.request", fake):
            with self.captureOnCommitCallbacks(execute=True):
                installment.mark_released()
        installment.refresh_from_db()


class CheckoutTests(PaystackTestCase):
    def verify(self, data):
        fake = FakePaystack(**{"/transaction/verify": FakeResponse(data)})
        with patch("payments.paystack.requests.request", fake):
            return self.client.get(reverse("payment_verify"), {"reference": data["reference"]})

    def test_checkout_sends_kobo_and_redirects_to_paystack(self):
        self.client.force_login(self.student_user)
        fake = FakePaystack(
            **{"/transaction/initialize": FakeResponse({"authorization_url": "https://checkout.paystack.com/x"})}
        )
        with patch("payments.paystack.requests.request", fake):
            response = self.client.post(reverse("payment_checkout", args=[self.booking.id]))
        self.assertEqual(response["Location"], "https://checkout.paystack.com/x")
        self.assertEqual(fake.calls[0][2]["json"]["amount"], 1000000)

    def test_part_wallet_payment_charges_only_the_rest(self):
        self.student.wallet_balance = Decimal("3000")
        self.student.save()
        self.client.force_login(self.student_user)
        fake = FakePaystack(**{"/transaction/initialize": FakeResponse({"authorization_url": "https://x.test/"})})
        with patch("payments.paystack.requests.request", fake):
            self.client.post(reverse("payment_checkout", args=[self.booking.id]), {"use_wallet": "1"})
        self.assertEqual(fake.calls[0][2]["json"]["amount"], 700000)
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal("3000"))  # not taken until paid

        self.verify(self.transaction(amount=700000, wallet="3000", reference=fake.calls[0][2]["json"]["reference"]))
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal("0"))
        self.assertEqual(Payment.objects.get(booking=self.booking).payment_status, "paid")

    def test_successful_callback_marks_booking_paid(self):
        self.client.force_login(self.student_user)
        response = self.verify(self.transaction())
        self.assertRedirects(response, reverse("payment_success"))
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, "accepted")
        self.assertEqual(PayoutInstallment.objects.filter(booking=self.booking).count(), 1)

    def test_short_payment_is_rejected(self):
        self.client.force_login(self.student_user)
        response = self.verify(self.transaction(amount=100))
        self.assertRedirects(response, reverse("payment_failed"))
        self.assertFalse(PayoutInstallment.objects.exists())

    def test_reference_for_another_booking_is_rejected(self):
        self.client.force_login(self.student_user)
        response = self.verify(self.transaction(reference="BOOKING-999-1"))
        self.assertRedirects(response, reverse("payment_failed"))
        self.assertFalse(PayoutInstallment.objects.exists())

    def test_another_student_cannot_verify(self):
        other = User.objects.create_user("other", "other@example.com", "pass12345")
        UserProfile.objects.create(user=other, role=UserProfile.ROLE_STUDENT, is_verified=True)
        self.client.force_login(other)
        self.assertEqual(self.verify(self.transaction()).status_code, 404)


class WebhookTests(PaystackTestCase):
    def post(self, event, *, secret=SECRET, fake=None):
        body = json.dumps(event).encode()
        signature = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
        with patch("payments.paystack.requests.request", fake or FakePaystack()):
            return self.client.post(
                reverse("paystack_webhook"),
                body,
                content_type="application/json",
                headers={"x-paystack-signature": signature},
            )

    def test_bad_signature_is_refused(self):
        response = self.post({"event": "charge.success", "data": {}}, secret="wrong")
        self.assertEqual(response.status_code, 401)

    def test_charge_success_twice_pays_once(self):
        data = self.transaction()
        fake = FakePaystack(**{"/transaction/verify": FakeResponse(data)})
        for _ in range(2):
            self.assertEqual(self.post({"event": "charge.success", "data": data}, fake=fake).status_code, 200)
        self.assertEqual(Payment.objects.filter(payment_status="paid").count(), 1)
        self.assertEqual(PayoutInstallment.objects.count(), 1)

    def test_transfer_events_update_the_installment(self):
        installment = self.paid_installment()
        self.release(installment, FakePaystack())
        event = {"status": "success", "reference": installment.transfer_reference}
        self.post({"event": "transfer.success", "data": event})
        installment.refresh_from_db()
        self.assertEqual(installment.transfer_status, "success")


class PayoutTests(PaystackTestCase):
    def test_bank_names_from_the_tutor_form_are_matched(self):
        with patch("payments.paystack.requests.request", FakePaystack()):
            self.assertEqual(find_bank_code("Access Bank", live=False), "044")
            self.assertEqual(find_bank_code("GTBank (Guaranty Trust Bank)", live=False), "058")
            self.assertEqual(find_bank_code("OPay", live=False), "999992")
            self.assertEqual(find_bank_code("United Bank for Africa (UBA)", live=False), "033")
            self.assertIsNone(find_bank_code("Some Unknown Bank", live=False))

    def test_release_sends_the_tutor_share_once(self):
        fake = FakePaystack()
        installment = self.paid_installment()
        self.release(installment, fake)
        self.release(installment, fake)
        self.assertEqual(installment.transfer_status, "pending")
        self.assertEqual(fake.count("/transfer"), 1)
        sent = [k["json"] for _, path, k in fake.calls if path == "/transfer"][0]
        self.assertEqual(sent["amount"], 800000)

    def test_wrong_account_name_sends_nothing(self):
        fake = FakePaystack(**{"/bank/resolve": FakeResponse({"account_name": "SOMEONE ELSE"})})
        installment = self.paid_installment()
        self.release(installment, fake)
        self.assertEqual(installment.transfer_status, "failed")
        self.assertEqual(fake.count("/transfer"), 0)

    def test_unknown_outcome_is_checked_not_resent(self):
        fake = FakePaystack(**{"/transfer": FakeResponse(status_code=502, ok=False)})
        installment = self.paid_installment()
        self.release(installment, fake)
        self.assertEqual(installment.transfer_status, "pending")

        fake = FakePaystack(**{"/transfer/verify": FakeResponse({"status": "success"})})
        with patch("payments.paystack.requests.request", fake):
            reconcile_payout(installment)
        installment.refresh_from_db()
        self.assertEqual(installment.transfer_status, "success")
        self.assertEqual(fake.count("/transfer"), 0)

    def test_retry_refuses_if_the_first_attempt_succeeded(self):
        installment = self.paid_installment()
        self.release(installment, FakePaystack(**{"/transfer": FakeResponse(ok=False, status_code=400)}))
        self.assertEqual(installment.transfer_status, "failed")
        fake = FakePaystack(**{"/transfer/verify": FakeResponse({"status": "success"})})
        with patch("payments.paystack.requests.request", fake):
            ok, _ = retry_payout(installment.pk)
        self.assertFalse(ok)
        self.assertEqual(fake.count("/transfer"), 0)

    def test_scheduled_job_releases_overdue_installments(self):
        installment = self.paid_installment()
        fake = FakePaystack(**{"/transfer/verify": FakeResponse({"status": "pending"})})
        with patch("payments.paystack.requests.request", fake):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(process_payouts(), 1)
        installment.refresh_from_db()
        self.assertEqual(installment.status, PayoutInstallment.STATUS_RELEASED)
        self.assertEqual(fake.count("/transfer"), 1)

    def test_old_flutterwave_payments_are_never_sent_automatically(self):
        fake = FakePaystack()
        installment = self.paid_installment(gateway="flutterwave")
        self.release(installment, fake)
        self.assertEqual(installment.transfer_status, "manual")
        self.assertEqual(fake.calls, [])

    @override_settings(PAYSTACK_AUTO_TRANSFERS=False)
    def test_nothing_is_sent_when_auto_transfers_are_off(self):
        fake = FakePaystack()
        installment = self.paid_installment()
        self.release(installment, fake)
        self.assertEqual(installment.transfer_status, "manual")
        self.assertEqual(fake.calls, [])


class AdminPageTests(PaystackTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(User.objects.create_superuser("boss", "boss@example.com", "pass12345"))

    def test_revenue_page_offers_retry_for_a_failed_transfer(self):
        installment = self.paid_installment()
        self.release(installment, FakePaystack(**{"/transfer": FakeResponse(ok=False, status_code=400)}))
        response = self.client.get(reverse("admin_revenue"))
        self.assertContains(response, "Retry Transfer")

    def test_paid_payout_cannot_be_put_on_hold(self):
        installment = self.paid_installment()
        self.release(installment, FakePaystack())
        self.client.post(reverse("admin_revenue"), {"action": "hold_installment", "installment_id": installment.pk})
        installment.refresh_from_db()
        self.assertEqual(installment.status, PayoutInstallment.STATUS_RELEASED)

    def test_admin_can_switch_between_test_and_live(self):
        self.client.post(reverse("admin_revenue"), {"action": "set_paystack_mode", "mode": "live"})
        self.assertTrue(current_live())
        self.assertContains(self.client.get(reverse("admin_revenue")), "Switch to Test mode")

    def test_payout_uses_the_keys_the_payment_was_made_with(self):
        PaystackSetting.objects.create(pk=1, mode="live")
        installment = self.paid_installment()
        installment.payment.livemode = False
        installment.payment.save()
        fake = FakePaystack()
        self.release(installment, fake)
        keys = {kwargs["headers"]["Authorization"] for _, _, kwargs in fake.calls}
        self.assertEqual(keys, {f"Bearer {SECRET}"})
