from datetime import timedelta

from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.contrib.auth.models import User
from django.db.models import Prefetch
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from django.views.decorators.http import require_POST

from ._utils import safe_next
from ..email_verification import email_verification_token, mark_verified, send_verification_email
from ..forms import LoginForm, ProfileForm, RefundRequestForm, RegisterForm
from ..models import Notification, PaymentOrder, RefundRequest, Ticket, Wishlist
from ..services import OrderError, create_refund_request, notify


class LoginView(auth_views.LoginView):
    template_name = "auth/login.html"
    authentication_form = LoginForm
    redirect_authenticated_user = True

    def form_valid(self, form):
        response = super().form_valid(form)
        # Session length = SESSION_IDLE_MINUTES of inactivity (settings), for every login method.
        _claim_guest_bookings(self.request.user)
        return response


def _claim_guest_bookings(user):
    """Attach guest orders/tickets made with the same email to the account.

    Only once the user has proven they own that email - otherwise anyone could register with
    someone else's address and take over their tickets.
    """
    profile = getattr(user, "profile", None)
    if not user.email or not (profile and profile.email_verified):
        return 0
    n = PaymentOrder.objects.filter(user__isnull=True, email__iexact=user.email).update(user=user)
    Ticket.objects.filter(user__isnull=True, purchaser_email__iexact=user.email).update(user=user)
    return n


def register(request):
    if request.user.is_authenticated:
        return redirect("home")
    form = RegisterForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        login(request, user, backend="ticket.backends.EmailOrUsernameBackend")
        send_verification_email(request, user)
        notify(user, "Welcome to MeroTicket 🎉", "Your account is ready. Start exploring events!")
        messages.success(request, f"Welcome, {user.first_name}! Your account has been created. "
                                  f"We sent a confirmation link to {user.email} - open it to see any "
                                  f"tickets you booked earlier as a guest.")
        return redirect(safe_next(request, reverse("home")))
    next_url = request.POST.get("next") or request.GET.get("next", "")
    return render(request, "auth/register.html", {"form": form, "next_url": next_url})


class PasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    """The reset link was emailed to user.email, so using it also proves the email is theirs.
    (Django's reset token includes the email, so a link sent before an email change won't work.)"""
    template_name = "auth/password_reset_confirm.html"
    success_url = reverse_lazy("password_reset_complete")

    def form_valid(self, form):
        response = super().form_valid(form)
        mark_verified(form.user)
        claimed = _claim_guest_bookings(form.user)
        if claimed:
            messages.success(self.request, f"{claimed} earlier booking{'s' if claimed != 1 else ''} "
                                           f"added to My Bookings.")
        return response


def verify_email(request, uidb64, token):
    """Link from the confirmation email: mark the email verified and claim guest bookings."""
    try:
        user = User.objects.select_related("profile").get(pk=force_str(urlsafe_base64_decode(uidb64)))
    except (User.DoesNotExist, ValueError, TypeError, OverflowError):
        user = None
    fallback = "profile" if request.user.is_authenticated else "login"

    if user is not None and user.profile.email_verified and request.user == user:
        messages.info(request, "Your email is already confirmed.")
        return redirect("profile")
    if user is None or not email_verification_token.check_token(user, token):
        messages.error(request, "This confirmation link is invalid or has expired. "
                                "Log in and use 'Resend confirmation email' to get a new one.")
        return redirect(fallback)

    mark_verified(user)
    claimed = _claim_guest_bookings(user)
    note = f" {claimed} earlier booking{'s' if claimed != 1 else ''} added to My Bookings." if claimed else ""
    if request.user == user:
        messages.success(request, f"Email confirmed.{note}")
        return redirect("bookings" if claimed else "profile")
    messages.success(request, f"Email confirmed.{note} Log in to continue.")
    return redirect(fallback)


@login_required
@require_POST
def resend_verification(request):
    if request.user.profile.email_verified:
        messages.info(request, "Your email is already confirmed.")
        return redirect("profile")
    key = "verification_sent_at"
    now = timezone.now().timestamp()
    if now - request.session.get(key, 0) < 60:
        messages.info(request, "We just sent a link. Please wait a minute and check your spam folder.")
    elif send_verification_email(request, request.user):
        request.session[key] = now
        messages.success(request, f"Confirmation link sent to {request.user.email}.")
    else:
        messages.error(request, "We couldn't send the email right now. Please try again later.")
    return redirect(safe_next(request, reverse("profile")))


def logout_view(request):
    logout(request)
    if request.GET.get("timeout"):
        # Sent here by app.js after SESSION_IDLE_MINUTES without activity: log in again, then go back
        mins = settings.SESSION_IDLE_MINUTES
        messages.info(request, f"You were logged out after {mins} minutes of inactivity. Please log in again.")
        nxt = safe_next(request, "")
        return redirect(reverse("login") + (f"?next={quote(nxt)}" if nxt else ""))
    messages.info(request, "You have been logged out.")
    return redirect("home")


def session_keepalive(request):
    """Pinged by app.js while the user is active (and by the open ticket scanner), so typing a long
    form or waiting at the gate doesn't end the session. Any request refreshes it
    (SESSION_SAVE_EVERY_REQUEST); this one just reports whether the user is still logged in."""
    resp = JsonResponse({"authenticated": request.user.is_authenticated,
                         "idle_seconds": settings.SESSION_COOKIE_AGE})
    resp["Cache-Control"] = "no-store"
    return resp


@login_required
def post_login(request):
    user = request.user
    if user.is_superuser:
        return redirect("panel_dashboard")
    if hasattr(user, "organizer") and user.organizer.approved:
        return redirect("organizer_dashboard")
    if user.is_staff or getattr(user, "gate_staff", None):
        return redirect("scanner_page")
    return redirect("profile")


# ---------------------------------------------------------------------------
# Customer account
# ---------------------------------------------------------------------------
@login_required
def profile(request):
    form = ProfileForm(
        request.POST or None, request.FILES or None, user=request.user,
        initial={
            "first_name": request.user.first_name, "last_name": request.user.last_name,
            "email": request.user.email, "phone": request.user.profile.phone,
            "email_notifications": request.user.profile.email_notifications,
        },
    )
    if request.method == "POST" and form.is_valid():
        form.save()
        if form.email_changed:
            send_verification_email(request, request.user)
            messages.success(request, f"Profile updated. We sent a confirmation link to {request.user.email}.")
        else:
            messages.success(request, "Profile updated.")
        return redirect("profile")
    orders = PaymentOrder.objects.filter(user=request.user)
    return render(request, "ticket/account/profile.html", {
        "form": form, "tab": "profile",
        "stats": {
            "bookings": orders.filter(status="paid").count(),
            "tickets": Ticket.objects.filter(user=request.user, payment_status="PAID").count(),
            "wishlist": Wishlist.objects.filter(user=request.user).count(),
        },
    })


@login_required
def bookings(request):
    recent = timezone.now() - timedelta(hours=24)
    orders = (PaymentOrder.objects.filter(user=request.user)
              .exclude(status=PaymentOrder.STATUS_PENDING, created_at__lt=recent)
              .prefetch_related("items__ticket_type__event", "tickets__ticket_type__event", "refund_requests"))
    tab = request.GET.get("filter", "all")
    if tab == "upcoming":
        orders = [o for o in orders if o.status == "paid" and any(not e.is_past for e in o.events)]
    elif tab == "past":
        orders = [o for o in orders if o.events and all(e.is_past for e in o.events)]
    return render(request, "ticket/account/bookings.html", {"orders": orders, "tab": "bookings", "filter": tab})


@login_required
def wishlist(request):
    items = Wishlist.objects.filter(user=request.user).select_related("event").prefetch_related(
        Prefetch("event__ticket_types"))
    return render(request, "ticket/account/wishlist.html", {"items": items, "tab": "wishlist"})


@login_required
def account_settings(request):
    # Google-only accounts have no password yet: let them set one (no "old password" to ask for)
    has_password = request.user.has_usable_password()
    form_class = PasswordChangeForm if has_password else SetPasswordForm
    form = form_class(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        update_session_auth_hash(request, user)
        messages.success(request, "Your password has been changed." if has_password else
                         "Password set. You can now sign in with your email or username and this password, "
                         "as well as with Google.")
        return redirect("account_settings")
    return render(request, "ticket/account/settings.html",
                  {"form": form, "tab": "settings", "has_password": has_password})


@login_required
def notifications(request):
    items = Notification.objects.filter(user=request.user)[:100]
    response = render(request, "ticket/account/notifications.html", {"items": items, "tab": "notifications"})
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    return response


@login_required
@require_POST
def refund_request(request, public_id):
    order = get_object_or_404(PaymentOrder, public_id=public_id, user=request.user)
    form = RefundRequestForm(request.POST)
    if not form.is_valid():
        errors = " ".join(" ".join(e) for e in form.errors.values())
        messages.error(request, f"Refund request not sent: {errors}")
        return redirect(order.get_absolute_url())
    d = form.cleaned_data
    events = order.events
    event = next((e for e in events if e.pk == d["event"]), None) if d["event"] else (
        events[0] if len(events) == 1 else None)
    if event is None:
        messages.error(request, "Choose which event's tickets you want refunded.")
        return redirect(order.get_absolute_url())
    try:
        create_refund_request(order, event, request.user, reason=d["reason"], payout_method=d["payout_method"],
                              account_name=d["account_name"], account_number=d.get("account_number") or "",
                              bank_name=d.get("bank_name") or "")
    except OrderError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Refund request for {event.name} submitted. We'll email you once it is reviewed.")
    return redirect(order.get_absolute_url())
