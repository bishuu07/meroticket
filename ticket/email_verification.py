"""Email ownership checks.

Guest bookings are matched to accounts by email, so an account may only claim them once its
owner has proven they control that inbox (clicked a link we emailed, or signed in with Google).
"""
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from .services import send_mail_safe


class EmailVerificationTokenGenerator(PasswordResetTokenGenerator):
    """Signed, expiring token (PASSWORD_RESET_TIMEOUT, 3 days by default).

    The hash includes the email and the verified flag, so a link stops working once it has been
    used or the user changes their email address.
    """
    key_salt = "ticket.email_verification.EmailVerificationTokenGenerator"

    def _make_hash_value(self, user, timestamp):
        return f"{user.pk}{(user.email or '').lower()}{user.profile.email_verified}{timestamp}"


email_verification_token = EmailVerificationTokenGenerator()


def verification_link(request, user):
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = email_verification_token.make_token(user)
    return request.build_absolute_uri(reverse("verify_email", args=[uid, token]))


def send_verification_email(request, user):
    if not user.email:
        return False
    body = (
        f"Hello {user.first_name or user.username},\n\n"
        f"Please confirm that {user.email} is your email address by opening this link:\n\n"
        f"{verification_link(request, user)}\n\n"
        f"Once confirmed, any tickets you booked as a guest with this email will appear in "
        f"My Bookings.\n\n"
        f"If you didn't create a MeroTicket account, you can ignore this email.\n\n"
        f"- The MeroTicket team"
    )
    return send_mail_safe("Confirm your email - MeroTicket", body, [user.email])


def mark_verified(user):
    profile = user.profile
    if not profile.email_verified:
        profile.email_verified = True
        profile.save(update_fields=["email_verified"])
