"""Automatic tutor payouts through Paystack Transfers.

A released installment moves through PayoutInstallment.transfer_status:
queued -> sending -> pending/otp -> success or failed.
"manual" means Paystack will never be asked to send it.

The rule throughout is that money must not be sent twice: the reference is
saved before Paystack is called, and an unclear answer is checked with Paystack
instead of being retried.
"""

import logging
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from . import paystack
from .models import PayoutInstallment, SupportTicket

logger = logging.getLogger(__name__)

# How long an unknown transfer is left alone before it is safe to send again.
NOT_FOUND_GRACE = timedelta(minutes=10)

BANK_ALIASES = {
    "gtbank": "Guaranty Trust Bank",
    "gtb": "Guaranty Trust Bank",
    "uba": "United Bank For Africa",
    "firstbank": "First Bank of Nigeria",
    "fcmb": "First City Monument Bank",
}

GENERIC_BANK_WORDS = {"bank", "plc", "limited", "ltd", "mfb", "microfinance", "digital", "services", "nigeria"}


def _squash(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _bank_keys(name):
    """Loose forms of a bank name: without generic words, plus any bracketed short name."""
    parts = [re.sub(r"\(.*?\)", " ", name)] + re.findall(r"\((.*?)\)", name)
    keys = set()
    for part in parts:
        words = [w for w in re.findall(r"[a-z0-9]+", part.lower()) if w not in GENERIC_BANK_WORDS]
        if words:
            keys.add("".join(words))
    return keys


def find_bank_code(bank_name, *, live):
    """Match the tutor's typed bank name to a Paystack bank code, or return None."""
    banks = cache.get("paystack_banks")
    if not banks:
        banks = paystack.list_banks(live=live)
        cache.set("paystack_banks", banks, 24 * 60 * 60)

    wanted = bank_name.strip()
    for key in _bank_keys(wanted) | {_squash(wanted)}:
        if key in BANK_ALIASES:
            wanted = BANK_ALIASES[key]
            break

    exact = {b["code"] for b in banks if _squash(b["name"]) == _squash(wanted)}
    if len(exact) == 1:
        return exact.pop()

    keys = _bank_keys(wanted)
    loose = {b["code"] for b in banks if keys & _bank_keys(b["name"])}
    return loose.pop() if len(loose) == 1 else None


def _names_match(saved, resolved):
    saved_words = set(re.findall(r"[a-z]+", saved.lower()))
    resolved_words = set(re.findall(r"[a-z]+", resolved.lower()))
    needed = min(2, len(saved_words), len(resolved_words))
    return needed > 0 and len(saved_words & resolved_words) >= needed


def _recipient_for(tutor, *, live):
    if not (tutor.bank_name and tutor.account_number and tutor.account_name):
        raise paystack.PaystackRejected("Tutor has not completed their bank details.")

    bank_code = find_bank_code(tutor.bank_name, live=live)
    if not bank_code:
        raise paystack.PaystackRejected(f"Bank '{tutor.bank_name}' was not recognised by Paystack.")

    account = paystack.resolve_account(tutor.account_number.strip(), bank_code, live=live)
    if not _names_match(tutor.account_name, account["account_name"]):
        raise paystack.PaystackRejected(
            f"Account name mismatch: the bank returned '{account['account_name']}'."
        )

    recipient = paystack.create_recipient(
        name=account["account_name"],
        account_number=tutor.account_number.strip(),
        bank_code=bank_code,
        live=live,
    )
    return recipient["recipient_code"]


def _set_transfer(installment, status, error="", **extra):
    installment.transfer_status = status
    installment.transfer_error = error[:255]
    installment.transfer_updated_at = timezone.now()
    for field, value in extra.items():
        setattr(installment, field, value)
    installment.save(update_fields=["transfer_status", "transfer_error", "transfer_updated_at", *extra])


def apply_transfer_status(installment, data):
    """Record what Paystack says about a transfer."""
    state = str(data.get("status", "")).lower()
    code = data.get("transfer_code") or installment.transfer_code
    if state == "success":
        _set_transfer(installment, "success", transfer_code=code)
    elif state in ("failed", "reversed", "abandoned", "blocked", "rejected"):
        reason = data.get("gateway_response") or f"Transfer {state}."
        _set_transfer(installment, "failed", error=str(reason), transfer_code=code)
    elif state == "otp":
        _set_transfer(
            installment, "otp", error="Waiting for an OTP. Disable transfer OTP in Paystack.", transfer_code=code
        )
    else:
        _set_transfer(installment, "pending", transfer_code=code)


def send_payout(installment_id):
    """Send one queued installment. Safe to call more than once."""
    if not settings.PAYSTACK_AUTO_TRANSFERS:
        return

    with transaction.atomic():
        installment = PayoutInstallment.objects.select_for_update().get(pk=installment_id)
        if (
            installment.status != PayoutInstallment.STATUS_RELEASED
            or installment.transfer_status != "queued"
        ):
            return
        attempts = installment.transfer_attempts
        reference = installment.transfer_reference
        if not reference:
            attempts += 1
            reference = f"mtc-payout-{installment.pk:06d}-{attempts:02d}-{secrets.token_hex(3)}"
        _set_transfer(installment, "sending", transfer_reference=reference, transfer_attempts=attempts)

    live = installment.payment.livemode
    try:
        recipient = _recipient_for(installment.booking.tutor, live=live)
    except paystack.PaystackError as exc:
        _set_transfer(installment, "failed", error=str(exc))
        logger.warning("Payout %s not sent: %s", installment.pk, exc)
        return

    try:
        data = paystack.initiate_transfer(
            amount=installment.tutor_payout,
            recipient=recipient,
            reference=reference,
            reason=f"MyteacherConnect payout, booking {installment.booking_id}",
            live=live,
        )
    except paystack.PaystackRejected as exc:
        _set_transfer(installment, "failed", error=str(exc))
        logger.warning("Paystack refused payout %s: %s", installment.pk, exc)
    except paystack.PaystackUnavailable as exc:
        _set_transfer(installment, "pending", error=str(exc))
        logger.warning("Payout %s outcome unknown, will check again: %s", installment.pk, exc)
    else:
        apply_transfer_status(installment, data)


def _lookup_transfer(installment):
    """Return Paystack's record of a transfer, or None if it has never heard of it."""
    try:
        return paystack.verify_transfer(installment.transfer_reference, live=installment.payment.livemode)
    except paystack.PaystackRejected as exc:
        if exc.status_code == 404 or "not found" in str(exc).lower():
            return None
        raise


def reconcile_payout(installment):
    """Ask Paystack what happened to a transfer that has not finished."""
    age = timezone.now() - (installment.transfer_updated_at or timezone.now())
    if installment.transfer_status == "sending" and age < NOT_FOUND_GRACE:
        return
    data = _lookup_transfer(installment)
    if data:
        apply_transfer_status(installment, data)
    elif age >= NOT_FOUND_GRACE:
        _set_transfer(installment, "queued")
        send_payout(installment.pk)


def retry_payout(installment_id):
    """Admin retry of a failed payout. Returns (ok, message)."""
    if not settings.PAYSTACK_AUTO_TRANSFERS:
        return False, "Automatic transfers are turned off (PAYSTACK_AUTO_TRANSFERS)."

    installment = PayoutInstallment.objects.get(pk=installment_id)
    if installment.status != PayoutInstallment.STATUS_RELEASED or installment.transfer_status != "failed":
        return False, "Only a failed payout can be retried."

    if installment.transfer_reference:
        try:
            data = _lookup_transfer(installment)
        except paystack.PaystackError as exc:
            return False, f"Could not check the earlier attempt, so nothing was sent: {exc}"
        if data and str(data.get("status", "")).lower() in ("success", "pending", "received", "otp"):
            apply_transfer_status(installment, data)
            return False, "The earlier attempt is not dead, so no new transfer was sent."

    # Conditional update so that two admins cannot both restart the same payout.
    claimed = PayoutInstallment.objects.filter(pk=installment.pk, transfer_status="failed").update(
        transfer_status="queued", transfer_reference="", transfer_error=""
    )
    if claimed:
        send_payout(installment.pk)
    installment.refresh_from_db()
    if installment.transfer_status == "failed":
        return False, f"Payout failed again: {installment.transfer_error}"
    return True, "Payout sent to Paystack."


def auto_release_due_installments():
    """Release installments whose student neither confirmed nor complained in time."""
    if not settings.PAYSTACK_AUTO_TRANSFERS:
        return 0

    cutoff = timezone.now() - timedelta(days=settings.PAYOUT_AUTO_RELEASE_GRACE_DAYS)
    due = (
        PayoutInstallment.objects.filter(
            status=PayoutInstallment.STATUS_AWAITING_STUDENT,
            auto_release_at__lte=cutoff,
            payment__payment_status__in=["paid", "released"],
        )
        .exclude(payment__gateway="flutterwave")
        .exclude(booking__status="cancelled")
        .exclude(
            booking__support_tickets__status__in=[SupportTicket.STATUS_OPEN, SupportTicket.STATUS_IN_REVIEW]
        )
    )
    return sum(1 for installment in due if installment.mark_released())


def process_payouts():
    """Everything the scheduled job does."""
    released = auto_release_due_installments()
    if settings.PAYSTACK_AUTO_TRANSFERS:
        unfinished = PayoutInstallment.objects.filter(transfer_status__in=["sending", "pending", "otp"])
        for installment in unfinished:
            try:
                reconcile_payout(installment)
            except paystack.PaystackError as exc:
                logger.warning("Could not check payout %s: %s", installment.pk, exc)
        for pk in PayoutInstallment.objects.filter(transfer_status="queued").values_list("pk", flat=True):
            send_payout(pk)
    return released
