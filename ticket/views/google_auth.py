"""Sign in with Google (OAuth 2.0 authorization-code flow, no extra packages).

Setup: create an OAuth client (type "Web application") in Google Cloud Console and
set GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET in .env. Add this redirect URI there:
    <your site>/auth/google/callback/
"""
import logging
import secrets
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.models import User
from django.shortcuts import redirect
from django.urls import reverse

from ..email_verification import mark_verified
from ..services import notify
from ._utils import safe_next
from .accounts import _claim_guest_bookings

log = logging.getLogger("ticket")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
SESSION_STATE = "google_oauth_state"
SESSION_NEXT = "google_oauth_next"
BACKEND = "ticket.backends.EmailOrUsernameBackend"


def google_enabled():
    return bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET)


def _redirect_uri(request):
    return request.build_absolute_uri(reverse("google_callback"))


def google_login(request):
    if not google_enabled():
        messages.error(request, "Google sign-in is not configured.")
        return redirect("login")
    if request.user.is_authenticated:
        return redirect("post_login")
    state = secrets.token_urlsafe(32)
    request.session[SESSION_STATE] = state
    request.session[SESSION_NEXT] = safe_next(request, "")
    params = {
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": _redirect_uri(request),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    }
    return redirect(f"{AUTH_URL}?{urlencode(params)}")


def google_callback(request):
    expected_state = request.session.pop(SESSION_STATE, None)
    next_url = request.session.pop(SESSION_NEXT, "")
    if request.GET.get("error"):
        messages.info(request, "Google sign-in was cancelled.")
        return redirect("login")
    code = request.GET.get("code")
    state = request.GET.get("state")
    if not google_enabled() or not code or not expected_state or not secrets.compare_digest(state or "", expected_state):
        messages.error(request, "Google sign-in failed. Please try again.")
        return redirect("login")

    try:
        token = requests.post(TOKEN_URL, data={
            "code": code,
            "client_id": settings.GOOGLE_CLIENT_ID,
            "client_secret": settings.GOOGLE_CLIENT_SECRET,
            "redirect_uri": _redirect_uri(request),
            "grant_type": "authorization_code",
        }, timeout=15)
        token.raise_for_status()
        info = requests.get(USERINFO_URL, headers={
            "Authorization": f"Bearer {token.json()['access_token']}",
        }, timeout=15)
        info.raise_for_status()
        info = info.json()
    except (requests.RequestException, KeyError, ValueError):
        log.exception("Google sign-in: token/userinfo request failed")
        messages.error(request, "Could not contact Google. Please try again.")
        return redirect("login")

    email = (info.get("email") or "").strip().lower()
    if not email or not info.get("email_verified"):
        messages.error(request, "Your Google account has no verified email address.")
        return redirect("login")

    user = User.objects.filter(email__iexact=email).order_by("id").first() \
        or User.objects.filter(username__iexact=email).order_by("id").first()
    created = user is None
    if created:
        user = User(username=email, email=email,
                    first_name=(info.get("given_name") or "")[:150],
                    last_name=(info.get("family_name") or "")[:150])
        user.set_unusable_password()  # signs in with Google only
        user.save()
    elif not user.is_active:
        messages.error(request, "This account has been disabled.")
        return redirect("login")

    password_removed = False
    if not user.profile.email_verified:
        if not created and user.has_usable_password() and not (user.is_staff or user.is_superuser):
            # Someone set a password on this account without ever proving they own the email -
            # possibly not the real owner. Google just proved ownership, so drop that password
            # (this also signs out every other session). The owner can set one via "Forgot password".
            # Staff / superusers are skipped: they are created on the server, never by self sign-up.
            user.set_unusable_password()
            user.save(update_fields=["password"])
            password_removed = True
        mark_verified(user)

    login(request, user, backend=BACKEND)
    if password_removed:
        messages.info(request, "Your email is now confirmed through Google. For safety the account's old password "
                               "was removed - use 'Forgot password' if you want to sign in with a password too.")
    # Session length = SESSION_IDLE_MINUTES of inactivity (settings), same as password logins
    _claim_guest_bookings(user)
    if created:
        notify(user, "Welcome to MeroTicket 🎉", "Your account is ready. Start exploring events!")
        messages.success(request, f"Welcome, {user.first_name or email}! Your account has been created.")
        return redirect(next_url or reverse("home"))
    return redirect(next_url or reverse("post_login"))
