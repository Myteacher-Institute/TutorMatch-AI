import json
import logging
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.models import UserProfile
from bookings.models import Booking

from . import paystack
from .emails import send_payment_failed_email, send_payment_success_email
from .models import Payment, PayoutInstallment
from .payouts import apply_transfer_status
from .services import create_weekly_payout_schedule


logger = logging.getLogger(__name__)

PAID_STATUSES = ["paid", "released"]


def payment_success(request):
    return render(request, "payments/payment_success.html")


def payment_failed(request):
    return render(request, "payments/payment_failed.html")


def _upsert_booking_payment(booking, *, status, reference="", transaction_id="", gateway="paystack",
                            wallet_amount=Decimal("0.00"), livemode=None):
    duplicates = Payment.objects.filter(booking=booking)
    if duplicates.count() > 1:
        keep = duplicates.order_by("-created_at").first()
        duplicates.exclude(pk=keep.pk).delete()

    payment, _ = Payment.objects.update_or_create(
        booking=booking,
        defaults={
            "amount": booking.amount,
            "payment_status": status,
            "gateway": gateway,
            "gateway_reference": reference,
            "gateway_transaction_id": transaction_id,
            "wallet_amount": wallet_amount,
            "livemode": paystack.live_from_reference(reference) if livemode is None else livemode,
        },
    )
    return payment


def _payment_status_for_booking(booking):
    payment = booking.payments.order_by("-created_at").first()
    if not payment:
        return "pending"
    return payment.payment_status


def _mark_booking_paid(booking):
    if booking.status == "pending":
        booking.status = "accepted"
        booking.save(update_fields=["status"])


def _activate_platform_managed_payouts(payment):
    if payment and payment.payment_status == "paid":
        create_weekly_payout_schedule(payment)


def _booking_id_for(data):
    """The booking a verified Paystack transaction belongs to, or None."""
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        return None
    booking_id = str(metadata.get("booking_id", ""))
    if booking_id.isdigit() and str(data.get("reference", "")).startswith(f"BOOKING-{booking_id}-"):
        return int(booking_id)
    return None


def finalize_payment(request, booking_id, data):
    """Mark a booking paid from a verified Paystack transaction.

    Called by both the browser callback and the webhook, so it must be safe to
    run twice. Returns (ok, message).
    """
    reference = str(data.get("reference", ""))
    wallet_amount = Decimal(str(data["metadata"].get("wallet_amount") or "0"))

    with transaction.atomic():
        booking = Booking.objects.select_for_update().get(pk=booking_id)
        paid = booking.payments.filter(payment_status__in=PAID_STATUSES).first()
        if paid:
            if paid.gateway_reference != reference:
                logger.error("Booking %s charged twice. Refund reference %s.", booking.id, reference)
            return True, "Payment verified successfully."

        due = paystack.to_kobo(booking.amount - wallet_amount)
        if str(data.get("currency", "")).upper() != "NGN" or int(data.get("amount", 0)) < due:
            _upsert_booking_payment(booking, status="failed", reference=reference)
            return False, "Payment amount did not match the booking amount."

        if wallet_amount > 0:
            profile = UserProfile.objects.select_for_update().get(pk=booking.student_id)
            if profile.wallet_balance < wallet_amount:
                logger.error("Booking %s: wallet credit %s was already spent.", booking.id, wallet_amount)
            profile.wallet_balance -= min(profile.wallet_balance, wallet_amount)
            profile.save(update_fields=["wallet_balance"])

        payment = _upsert_booking_payment(
            booking,
            status="paid",
            reference=reference,
            transaction_id=str(data.get("id", "")),
            wallet_amount=wallet_amount,
        )
        _activate_platform_managed_payouts(payment)
        _mark_booking_paid(booking)

    try:
        send_payment_success_email(request, booking)
    except Exception:
        logger.exception("Could not send payment email for booking %s", booking.id)
    return True, "Payment verified successfully."


def refund_payment(payment, amount):
    """Refund part or all of a payment. Returns (ok, message).

    Money paid through Paystack goes back through Paystack; any part paid with
    wallet credit goes back to the wallet.
    """
    if payment.gateway == "flutterwave":
        return False, "This was paid through the old Flutterwave account. Refund the student manually."

    refunded_before = sum(
        (i.amount for i in payment.installments.filter(status=PayoutInstallment.STATUS_REFUNDED)),
        Decimal("0.00"),
    )
    card_left = max(payment.amount - payment.wallet_amount - refunded_before, Decimal("0.00"))
    to_card = min(amount, card_left)
    if to_card > 0:
        try:
            paystack.refund(payment.gateway_reference, to_card, live=payment.livemode)
        except paystack.PaystackError as exc:
            return False, str(exc)

    to_wallet = amount - to_card
    if to_wallet > 0:
        profile = payment.booking.student
        profile.refresh_from_db(fields=["wallet_balance"])
        profile.wallet_balance += to_wallet
        profile.save(update_fields=["wallet_balance"])
    return True, "Refund initiated."


@login_required
def checkout(request, booking_id):
    booking = get_object_or_404(
        Booking.objects.select_related("tutor__user__user", "student__user"),
        id=booking_id,
        student__user=request.user,
    )

    if booking.payments.filter(payment_status__in=PAID_STATUSES).exists():
        messages.info(request, "This booking has already been paid for.")
        return redirect("student_bookings")

    if request.method == "POST":
        profile = getattr(request.user, "profile", None)
        balance = profile.wallet_balance if profile else Decimal("0.00")
        use_wallet = request.POST.get("use_wallet") == "1"

        if balance >= booking.amount:
            with transaction.atomic():
                profile = UserProfile.objects.select_for_update().get(pk=profile.pk)
                if profile.wallet_balance >= booking.amount:
                    profile.wallet_balance -= booking.amount
                    profile.save(update_fields=["wallet_balance"])
                    payment = _upsert_booking_payment(
                        booking,
                        status="paid",
                        gateway="wallet",
                        reference=f"WALLET-{booking.id}-{timezone_now_ref()}",
                        wallet_amount=booking.amount,
                        livemode=True,
                    )
                    _activate_platform_managed_payouts(payment)
                    _mark_booking_paid(booking)
                    messages.success(
                        request,
                        f"Booking #{booking.id} paid instantly using \u20a6{booking.amount} from your platform wallet credit!",
                    )
                    return redirect(f"{reverse('payment_success')}?booking_id={booking.id}")

        live = paystack.current_live()
        if not paystack.is_configured(live):
            messages.error(request, paystack.configuration_error(live))
            return redirect("payment_failed")

        # Wallet credit is only taken once Paystack confirms the rest was paid.
        wallet_amount = min(balance, booking.amount) if use_wallet else Decimal("0.00")
        reference = f"BOOKING-{booking.id}-{timezone_now_ref()}-{'live' if live else 'test'}"
        _upsert_booking_payment(booking, status="pending", reference=reference, wallet_amount=wallet_amount)
        try:
            data = paystack.initialize_transaction(
                email=request.user.email or f"{request.user.username}@example.com",
                amount=booking.amount - wallet_amount,
                reference=reference,
                callback_url=request.build_absolute_uri(reverse("payment_verify")),
                metadata={"booking_id": booking.id, "wallet_amount": str(wallet_amount)},
                live=live,
            )
            return redirect(data["authorization_url"])
        except paystack.PaystackUnavailable:
            logger.exception("Paystack initialization failed for booking %s", booking.id)
            messages.error(request, "Payment gateway unavailable. Please try again.")
        except paystack.PaystackRejected as exc:
            _upsert_booking_payment(booking, status="failed", reference=reference)
            logger.warning("Paystack rejected booking %s: %s", booking.id, exc)
            messages.error(request, str(exc))
        return redirect("payment_failed")

    commission = booking.amount * Decimal("0.20")
    template_context = {
        "booking": booking,
        "commission": commission,
        "tutor_payout": booking.amount - commission,
        "tutor_subjects": booking.tutor.subjects.all(),
        "paystack_ready": paystack.is_configured(),
        "paystack_test_mode": not paystack.current_live(),
        "payment_status": _payment_status_for_booking(booking),
    }
    return render(request, "payments/checkout.html", template_context)


@login_required
def verify_payment(request):
    reference = request.GET.get("reference") or request.GET.get("trxref")
    if not reference:
        messages.error(request, "Missing payment reference.")
        return redirect("payment_failed")

    try:
        data = paystack.verify_transaction(reference, live=paystack.live_from_reference(reference))
    except paystack.PaystackError:
        logger.exception("Paystack verification failed for %s", reference)
        messages.error(request, "We could not confirm your payment yet. Check your bookings again shortly.")
        return redirect("payment_failed")

    booking_id = _booking_id_for(data)
    if booking_id is None:
        messages.error(request, "Payment reference did not match a booking.")
        return redirect("payment_failed")
    booking = get_object_or_404(Booking, id=booking_id, student__user=request.user)

    state = data.get("status")
    if state == "success":
        ok, message = finalize_payment(request, booking.id, data)
        if ok:
            messages.success(request, message)
            return redirect("payment_success")
        messages.error(request, message)
        return redirect("payment_failed")

    if state in ("pending", "ongoing", "processing", "queued"):
        messages.info(request, "Your payment is still processing. We will update the booking once it is confirmed.")
        return redirect("student_bookings")

    if not booking.payments.filter(payment_status__in=PAID_STATUSES).exists():
        _upsert_booking_payment(booking, status="failed", reference=reference)
        send_payment_failed_email(request, booking)
    messages.error(request, "Payment was not completed.")
    return redirect("payment_failed")


@csrf_exempt
@require_POST
def paystack_webhook(request):
    live = paystack.signature_mode(request.body, request.headers.get("x-paystack-signature", ""))
    if live is None:
        return HttpResponse(status=401)

    try:
        event = json.loads(request.body)
        name, data = event["event"], event["data"]
    except (ValueError, KeyError, TypeError):
        return HttpResponse(status=400)

    if name == "charge.success":
        if paystack.live_from_reference(data.get("reference", "")) != live:
            logger.warning("Webhook mode does not match reference %s.", data.get("reference"))
            return HttpResponse(status=200)
        try:
            verified = paystack.verify_transaction(data.get("reference", ""), live=live)
        except paystack.PaystackUnavailable:
            return HttpResponse(status=503)  # Paystack will deliver the event again.
        except paystack.PaystackRejected as exc:
            logger.warning("Webhook reference could not be verified: %s", exc)
            return HttpResponse(status=200)
        booking_id = _booking_id_for(verified)
        if verified.get("status") == "success" and booking_id:
            if Booking.objects.filter(pk=booking_id).exists():
                ok, message = finalize_payment(request, booking_id, verified)
                if not ok:
                    logger.warning("Webhook payment for booking %s not applied: %s", booking_id, message)
            else:
                logger.error("Paid booking %s no longer exists. Reference %s.", booking_id, verified.get("reference"))

    elif name.startswith("transfer."):
        reference = data.get("reference")
        installment = PayoutInstallment.objects.filter(transfer_reference=reference).first() if reference else None
        if installment and installment.payment.livemode == live:
            apply_transfer_status(installment, data)

    return HttpResponse(status=200)


def timezone_now_ref():
    return timezone.now().strftime("%Y%m%d%H%M%S%f")
