"""Small client for the Paystack REST API."""

import hashlib
import hmac
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import quote

import requests
from django.conf import settings

BASE_URL = "https://api.paystack.co"
TIMEOUT = 20


class PaystackError(Exception):
    """Base class for Paystack failures. The message is safe to show to admins."""


class PaystackRejected(PaystackError):
    """Paystack answered and refused the request, so nothing happened."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class PaystackUnavailable(PaystackError):
    """No trustworthy answer. The request may or may not have been processed."""


def current_live():
    """The mode new payments use: the admin's choice, else PAYSTACK_MODE."""
    from .models import PaystackSetting

    mode = PaystackSetting.objects.values_list("mode", flat=True).first() or settings.PAYSTACK_MODE
    return mode == "live"


def live_from_reference(reference):
    """Booking references end in -live or -test so they are checked with the right key."""
    ending = str(reference).rsplit("-", 1)[-1]
    if ending in ("live", "test"):
        return ending == "live"
    return current_live()


def _key_name(live):
    return "PAYSTACK_LIVE_SECRET_KEY" if live else "PAYSTACK_TEST_SECRET_KEY"


def secret_key(live):
    return getattr(settings, _key_name(live), "").strip()


def configuration_error(live=None):
    live = current_live() if live is None else live
    prefix = "sk_live_" if live else "sk_test_"
    if not secret_key(live):
        return f"Paystack is not configured. Add {_key_name(live)} to your .env file."
    if not secret_key(live).startswith(prefix):
        return f"{_key_name(live)} must start with {prefix}."
    return ""


def is_configured(live=None):
    return not configuration_error(live)


def to_kobo(amount):
    return int((Decimal(str(amount)) * 100).to_integral_value(rounding=ROUND_HALF_UP))


def signature_mode(raw_body, signature):
    """Check x-paystack-signature (HMAC SHA512 of the raw body).

    Returns True for a live event, False for a test event, None if unsigned or forged.
    """
    if not signature:
        return None
    for live in (True, False):
        key = secret_key(live)
        if key:
            expected = hmac.new(key.encode(), raw_body, hashlib.sha512).hexdigest()
            if hmac.compare_digest(expected.encode(), signature.encode()):
                return live
    return None


def _request(method, path, *, live, **kwargs):
    if not is_configured(live):
        raise PaystackRejected(configuration_error(live))
    try:
        response = requests.request(
            method,
            f"{BASE_URL}{path}",
            headers={"Authorization": f"Bearer {secret_key(live)}"},
            timeout=TIMEOUT,
            **kwargs,
        )
        body = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise PaystackUnavailable("Paystack did not return a usable response.") from exc

    if response.status_code >= 500 or response.status_code == 429:
        raise PaystackUnavailable(body.get("message") or "Paystack is temporarily unavailable.")
    if response.status_code >= 400 or not body.get("status"):
        raise PaystackRejected(body.get("message") or "Paystack rejected the request.", response.status_code)
    return body.get("data")


def initialize_transaction(*, email, amount, reference, callback_url, metadata, live):
    return _request("POST", "/transaction/initialize", live=live, json={
        "email": email,
        "amount": to_kobo(amount),
        "currency": "NGN",
        "reference": reference,
        "callback_url": callback_url,
        "metadata": metadata,
    })


def verify_transaction(reference, *, live):
    return _request("GET", f"/transaction/verify/{quote(str(reference), safe='')}", live=live)


def refund(reference, amount, *, live):
    return _request("POST", "/refund", live=live, json={"transaction": reference, "amount": to_kobo(amount)})


def list_banks(*, live):
    return _request("GET", "/bank", params={"currency": "NGN", "perPage": 100}, live=live)


def resolve_account(account_number, bank_code, *, live):
    return _request("GET", "/bank/resolve", params={"account_number": account_number, "bank_code": bank_code}, live=live)


def create_recipient(*, name, account_number, bank_code, live):
    return _request("POST", "/transferrecipient", live=live, json={
        "type": "nuban",
        "name": name,
        "account_number": account_number,
        "bank_code": bank_code,
        "currency": "NGN",
    })


def initiate_transfer(*, amount, recipient, reference, reason, live):
    return _request("POST", "/transfer", live=live, json={
        "source": "balance",
        "amount": to_kobo(amount),
        "currency": "NGN",
        "recipient": recipient,
        "reference": reference,
        "reason": reason,
    })


def verify_transfer(reference, *, live):
    return _request("GET", f"/transfer/verify/{quote(str(reference), safe='')}", live=live)
