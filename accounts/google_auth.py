"""Continue with Google (OAuth 2.0 authorization code flow)."""

import logging
import re
import secrets
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login as auth_login
from django.contrib.auth.models import User
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

from .account_emails import send_admin_new_tutor_notification
from .forms import GoogleSignupForm
from .models import UserProfile

logger = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
BACKEND = "django.contrib.auth.backends.ModelBackend"


def is_configured():
    return bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET)


def _redirect_uri(request):
    """Must match an "Authorised redirect URI" in Google Cloud exactly."""
    uri = request.build_absolute_uri(reverse("google_callback"))
    if not settings.DEBUG:
        uri = uri.replace("http://", "https://", 1)
    return uri


def _fail(request, message):
    messages.error(request, message)
    return redirect("login")


def _safe_next(request, url):
    if url and url_has_allowed_host_and_scheme(url, {request.get_host()}, require_https=request.is_secure()):
        return url
    return ""


def google_start(request):
    if not is_configured():
        return _fail(request, "Google sign-in is not set up yet.")

    state = secrets.token_urlsafe(32)
    request.session["google_oauth"] = {
        "state": state,
        "role": "tutor" if request.GET.get("role") == "tutor" else "student",
        "next": _safe_next(request, request.GET.get("next", "")),
    }
    query = urlencode({
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": _redirect_uri(request),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    })
    return redirect(f"{AUTH_URL}?{query}")


def _fetch_google_account(request, code):
    token = requests.post(TOKEN_URL, timeout=15, data={
        "code": code,
        "client_id": settings.GOOGLE_CLIENT_ID,
        "client_secret": settings.GOOGLE_CLIENT_SECRET,
        "redirect_uri": _redirect_uri(request),
        "grant_type": "authorization_code",
    })
    token.raise_for_status()
    info = requests.get(
        USERINFO_URL,
        headers={"Authorization": f"Bearer {token.json()['access_token']}"},
        timeout=15,
    )
    info.raise_for_status()
    return info.json()


def google_callback(request):
    saved = request.session.pop("google_oauth", None)
    state = request.GET.get("state", "")
    if not saved or not secrets.compare_digest(saved["state"].encode(), state.encode()):
        return _fail(request, "Google sign-in expired. Please try again.")
    code = request.GET.get("code")
    if not code:
        return _fail(request, "Google sign-in was cancelled.")

    try:
        account = _fetch_google_account(request, code)
    except (requests.RequestException, ValueError, KeyError):
        logger.exception("Google sign-in failed")
        return _fail(request, "Could not sign in with Google. Please try again.")

    email = str(account.get("email", "")).strip().lower()
    if not email or account.get("email_verified") not in (True, "true"):
        return _fail(request, "Your Google email address is not verified.")

    users = User.objects.filter(email__iexact=email)
    if not users:
        request.session["google_signup"] = {
            "email": email,
            "first_name": str(account.get("given_name", ""))[:150],
            "last_name": str(account.get("family_name", ""))[:150],
            "role": saved["role"],
            "next": saved["next"],
        }
        return redirect("google_complete")

    if len(users) > 1:
        return _fail(request, "More than one account uses this email. Sign in with your username and password.")
    return _sign_in(request, users[0], saved["next"])


def _sign_in(request, user, next_url):
    if not user.is_active:
        return _fail(request, "This account has been disabled. Contact support.")
    profile, _ = UserProfile.objects.get_or_create(user=user)
    if user.is_staff or user.is_superuser or profile.role == UserProfile.ROLE_ADMIN:
        return _fail(request, "Admin accounts must sign in with a password.")

    if not profile.is_verified:
        # Nobody ever proved they own this email until now, so whoever set the
        # password may not be this person. Remove it; Google proves ownership.
        user.set_unusable_password()
        user.save(update_fields=["password"])
        profile.mark_email_verified()
        profile.save()

    auth_login(request, user, backend=BACKEND)
    if next_url:
        return redirect(next_url)
    return redirect("tutor_dashboard" if profile.role == UserProfile.ROLE_TUTOR else "student_dashboard")


def _free_username(email):
    base = re.sub(r"[^\w.+-]", "", email.split("@")[0])[:140] or "user"
    username, number = base, 1
    while User.objects.filter(username__iexact=username).exists():
        number += 1
        username = f"{base}{number}"
    return username


def google_complete(request):
    """A new Google user picks a role, gives a phone number and accepts the terms."""
    data = request.session.get("google_signup")
    if not data:
        return redirect("register")

    form = GoogleSignupForm(request.POST or None, initial={"role_selection": data["role"]})
    if request.method == "POST" and form.is_valid():
        if User.objects.filter(email__iexact=data["email"]).exists():
            request.session.pop("google_signup", None)
            return _fail(request, "An account with this email already exists. Please sign in.")

        with transaction.atomic():
            user = User(
                username=_free_username(data["email"]),
                email=data["email"],
                first_name=data["first_name"],
                last_name=data["last_name"],
            )
            user.set_unusable_password()
            user.save()
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.role = form.cleaned_data["role_selection"]
            profile.phone_number = form.cleaned_data["phonenumber"]
            profile.mark_email_verified()
            profile.save()

        request.session.pop("google_signup", None)
        if profile.role == UserProfile.ROLE_TUTOR:
            try:
                send_admin_new_tutor_notification(request, profile)
            except Exception:
                logger.exception("Failed to send admin notification for new tutor %s", user.pk)
        messages.success(request, "Your account is ready.")
        return _sign_in(request, user, data["next"])

    return render(request, "accounts/google_complete.html", {"form": form, "google": data})
