import json
import re
from io import BytesIO, StringIO
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    Cart, CartItem, Category, Coupon, Event, GateStaff, Notification, OfflineBatch, Organizer, PaymentOrder, RefundRequest,
    Review, ScanLog, Ticket, TicketType, Wishlist,
)
from .services import cancel_event, create_order, finalize_order

TEST_SETTINGS = dict(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    KHALTI_SECRET_KEY="test", FONEPAY_SECRET_KEY="test", FONEPAY_MERCHANT_CODE="123",
    FONEPAY_API_VERSION="v1",  # don't inherit the developer's .env; v2 tests override this
    SEAT_ALERTS_ASYNC=False,  # send organizer seat alerts inline so tests can read mail.outbox
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)


@override_settings(**TEST_SETTINGS)
class Base(TestCase):
    def setUp(self):
        now = timezone.now()
        self.cat = Category.objects.create(name="Music", icon="🎸")
        self.event = Event.objects.create(
            name="Rock Night", image="event_images/x.jpg", date=now + timedelta(days=10),
            location="Kathmandu", category=self.cat, status=Event.STATUS_APPROVED,
        )
        self.vip = TicketType.objects.create(
            event=self.event, name="VIP", price=Decimal("5000"), limit=5,
            valid_from=now - timedelta(hours=1), valid_until=now + timedelta(days=11),
        )
        self.gold = TicketType.objects.create(
            event=self.event, name="Gold", price=Decimal("3000"), limit=100,
            valid_from=now - timedelta(hours=1), valid_until=now + timedelta(days=11),
        )
        self.user = User.objects.create_user("ram@example.com", "ram@example.com", "S3cure-pass!", first_name="Ram")
        self.user.profile.phone = "9800000000"
        self.user.profile.save()

    def login(self, user=None):
        self.client.force_login(user or self.user)

    def make_paid_order(self, qty=2, user=None):
        order = create_order(lines=[(self.gold, qty, self.gold.price)], name="Ram", phone="9800000000",
                             email="ram@example.com", user=user or self.user)
        result, tickets = finalize_order(order.pk, "TX1", {"ok": True}, payment_method="khalti")
        self.assertEqual(result, "ok")
        return PaymentOrder.objects.get(pk=order.pk), tickets


class PublicPagesTests(Base):
    def test_pages_render(self):
        for url in [reverse("home"), reverse("event_list"), reverse("event_list") + "?q=rock&sort=price",
                    reverse("category", args=["music"]), self.event.get_absolute_url(),
                    reverse("testimonials"), reverse("terms"), reverse("page", args=["privacy"]),
                    reverse("page", args=["about"]), reverse("page", args=["contact"]), reverse("login"), reverse("register"),
                    reverse("password_reset")]:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_unpublished_event_hidden(self):
        self.event.status = Event.STATUS_PENDING
        self.event.save()
        self.assertEqual(self.client.get(self.event.get_absolute_url()).status_code, 404)
        self.assertNotContains(self.client.get(reverse("home")), "Rock Night")

    def test_search_filters(self):
        r = self.client.get(reverse("event_list"), {"q": "nothing-matches"})
        self.assertNotContains(r, "Rock Night")
        r = self.client.get(reverse("event_list"), {"price_max": "2000"})
        self.assertNotContains(r, "Rock Night")
        r = self.client.get(reverse("event_list"), {"price_max": "4000", "city": "kathmandu"})
        self.assertContains(r, "Rock Night")

    def test_early_bird_price(self):
        self.gold.early_bird_price = Decimal("2000")
        self.gold.early_bird_until = timezone.now() + timedelta(days=1)
        self.gold.save()
        self.assertEqual(self.gold.current_price, Decimal("2000"))
        self.assertContains(self.client.get(self.event.get_absolute_url()), "Early Bird Tickets Are Available")


class AuthTests(Base):
    def test_register_and_login_with_email(self):
        r = self.client.post(reverse("register"), {
            "first_name": "Sita", "last_name": "K", "email": "Sita@Example.com", "phone": "9812345678",
            "password1": "Very-strong-99", "password2": "Very-strong-99", "agree": "on"})
        self.assertEqual(r.status_code, 302)
        u = User.objects.get(email="sita@example.com")
        self.assertEqual(u.profile.phone, "9812345678")
        self.client.logout()
        r = self.client.post(reverse("login"), {"username": "SITA@example.com", "password": "Very-strong-99"})
        self.assertEqual(r.status_code, 302)

    def test_register_rejects_bad_phone_and_mismatch(self):
        r = self.client.post(reverse("register"), {
            "first_name": "A", "last_name": "B", "email": "a@b.com", "phone": "12345",
            "password1": "Very-strong-99", "password2": "nope", "agree": "on"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(User.objects.filter(email="a@b.com").exists())

    def test_guest_orders_claimed_on_login(self):
        self.user.profile.email_verified = True
        self.user.profile.save()
        order = create_order(lines=[(self.gold, 1, self.gold.price)], name="Ram", phone="9800000000",
                             email="RAM@example.com")
        self.client.post(reverse("login"), {"username": "ram@example.com", "password": "S3cure-pass!"})
        order.refresh_from_db()
        self.assertEqual(order.user, self.user)

    def test_guest_orders_not_claimed_when_email_unverified(self):
        order = create_order(lines=[(self.gold, 1, self.gold.price)], name="Ram", phone="9800000000",
                             email="ram@example.com")
        self.client.post(reverse("login"), {"username": "ram@example.com", "password": "S3cure-pass!"})
        order.refresh_from_db()
        self.assertIsNone(order.user)


class EmailVerificationTests(Base):
    """Guest bookings are only attached to an account whose owner proved the email is theirs."""

    REG = {"first_name": "Hari", "last_name": "K", "phone": "9812345678",
           "password1": "Very-strong-99", "password2": "Very-strong-99", "agree": "on"}

    def _guest_order(self, email="victim@example.com"):
        order, _ = self.make_paid_order(qty=1)
        PaymentOrder.objects.filter(pk=order.pk).update(user=None, email=email)
        order.tickets.update(user=None, purchaser_email=email)
        return order

    def _link(self):
        match = re.search(r"https?://\S+/verify-email/\S+/", mail.outbox[-1].body)
        self.assertIsNotNone(match)
        return match.group(0).split("testserver", 1)[1]

    def test_register_with_someone_elses_email_does_not_claim_their_tickets(self):
        order = self._guest_order()
        mail.outbox.clear()
        self.client.post(reverse("register"), {**self.REG, "email": "victim@example.com"})
        attacker = User.objects.get(email="victim@example.com")
        order.refresh_from_db()
        self.assertIsNone(order.user)
        self.assertFalse(order.tickets.filter(user=attacker).exists())
        self.assertEqual(mail.outbox[-1].to, ["victim@example.com"])  # link goes to the real inbox
        self.assertContains(self.client.get(reverse("bookings")), reverse("resend_verification"))  # banner shown

    def test_confirmation_link_verifies_and_claims(self):
        order = self._guest_order()
        mail.outbox.clear()
        self.client.post(reverse("register"), {**self.REG, "email": "victim@example.com"})
        user = User.objects.get(email="victim@example.com")
        r = self.client.get(self._link())
        self.assertRedirects(r, reverse("bookings"), fetch_redirect_response=False)
        user.profile.refresh_from_db()
        self.assertTrue(user.profile.email_verified)
        order.refresh_from_db()
        self.assertEqual(order.user, user)
        self.assertTrue(order.tickets.filter(user=user).exists())

    def test_link_from_another_browser_also_works(self):
        self._guest_order()
        self.client.post(reverse("register"), {**self.REG, "email": "victim@example.com"})
        link = self._link()
        self.client.logout()
        r = self.client.get(link)
        self.assertRedirects(r, reverse("login"), fetch_redirect_response=False)
        self.assertTrue(User.objects.get(email="victim@example.com").profile.email_verified)

    def test_bad_token_rejected(self):
        self.client.post(reverse("register"), {**self.REG, "email": "victim@example.com"})
        uid = self._link().split("/")[2]
        self.client.get(f"/verify-email/{uid}/bad-token/")
        self.assertFalse(User.objects.get(email="victim@example.com").profile.email_verified)

    def test_changing_email_needs_new_confirmation(self):
        self.user.profile.email_verified = True
        self.user.profile.save()
        order = self._guest_order("other@example.com")
        self.login()
        mail.outbox.clear()
        self.client.post(reverse("profile"), {"first_name": "Ram", "last_name": "", "phone": "9800000000",
                                              "email": "other@example.com", "email_notifications": "on"})
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "other@example.com")
        self.assertFalse(self.user.profile.email_verified)
        # logging in again must not claim the bookings of the new (unconfirmed) address
        self.client.logout()
        self.client.post(reverse("login"), {"username": "ram@example.com", "password": "S3cure-pass!"})
        order.refresh_from_db()
        self.assertIsNone(order.user)
        self.assertEqual(mail.outbox[-1].to, ["other@example.com"])

    def test_old_link_stops_working_after_email_change(self):
        self.login()
        self.client.post(reverse("resend_verification"))
        old_link = self._link()
        self.client.post(reverse("profile"), {"first_name": "Ram", "last_name": "", "phone": "9800000000",
                                              "email": "new@example.com", "email_notifications": "on"})
        self.client.get(old_link)
        self.user.profile.refresh_from_db()
        self.assertFalse(self.user.profile.email_verified)

    def test_password_reset_verifies_email_and_claims(self):
        order = self._guest_order("ram@example.com")
        mail.outbox.clear()
        self.client.post(reverse("password_reset"), {"email": "ram@example.com"})
        link = re.search(r"https?://testserver(/password-reset/\S+/)", mail.outbox[-1].body).group(1)
        r = self.client.get(link)  # Django swaps the token for a session and redirects to .../set-password/
        r = self.client.post(r.url, {"new_password1": "Brand-new-pass-77", "new_password2": "Brand-new-pass-77"})
        self.assertRedirects(r, reverse("password_reset_complete"), fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("Brand-new-pass-77"))
        self.assertTrue(self.user.profile.email_verified)
        order.refresh_from_db()
        self.assertEqual(order.user, self.user)

    def test_google_only_account_can_set_password_via_reset(self):
        # e.g. Google sign-in removed an unconfirmed password - "Forgot password" must still work
        self.user.set_unusable_password()
        self.user.save()
        mail.outbox.clear()
        self.client.post(reverse("password_reset"), {"email": "RAM@example.com"})
        self.assertEqual(len(mail.outbox), 1)
        link = re.search(r"https?://testserver(/password-reset/\S+/)", mail.outbox[-1].body).group(1)
        r = self.client.get(link)
        self.client.post(r.url, {"new_password1": "Brand-new-pass-77", "new_password2": "Brand-new-pass-77"})
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("Brand-new-pass-77"))

    def test_password_reset_ignores_inactive_and_unknown(self):
        self.user.is_active = False
        self.user.save()
        mail.outbox.clear()
        self.client.post(reverse("password_reset"), {"email": "ram@example.com"})
        self.client.post(reverse("password_reset"), {"email": "nobody@example.com"})
        self.assertEqual(len(mail.outbox), 0)

    def test_failed_password_reset_does_not_verify(self):
        self._guest_order("ram@example.com")
        self.client.post(reverse("password_reset"), {"email": "ram@example.com"})
        link = re.search(r"https?://testserver(/password-reset/\S+/)", mail.outbox[-1].body).group(1)
        r = self.client.get(link)
        self.client.post(r.url, {"new_password1": "Brand-new-pass-77", "new_password2": "mismatch"})
        self.user.profile.refresh_from_db()
        self.assertFalse(self.user.profile.email_verified)

    def test_resend_is_rate_limited(self):
        self.login()
        mail.outbox.clear()
        self.client.post(reverse("resend_verification"))
        self.client.post(reverse("resend_verification"))
        self.assertEqual(len(mail.outbox), 1)


class CartCheckoutTests(Base):
    def test_cart_flow_with_coupon_and_khalti(self):
        self.login()
        self.client.post(reverse("cart_add"), {"qty_%d" % self.gold.pk: 2, "qty_%d" % self.vip.pk: 1,
                                               "action": "cart"})
        cart = Cart.objects.get(user=self.user)
        self.assertEqual(cart.items.count(), 2)
        Coupon.objects.create(code="ROCK10", discount_value=10)
        self.client.post(reverse("coupon_apply"), {"code": "rock10", "next": reverse("cart")})
        cart.refresh_from_db()
        self.assertEqual(cart.coupon.code, "ROCK10")
        self.assertEqual(self.client.get(reverse("cart")).status_code, 200)
        self.assertEqual(self.client.get(reverse("checkout")).status_code, 200)

        fake = mock.Mock(status_code=200)
        fake.json.return_value = {"pidx": "PIDX1", "payment_url": "https://pay.khalti.com/?pidx=PIDX1"}
        with mock.patch("ticket.payments.requests.post", return_value=fake) as post:
            r = self.client.post(reverse("checkout"), {"name": "Ram", "email": "ram@example.com",
                                                       "phone": "9800000000", "payment_method": "khalti",
                                                       "agree": "on"})
        self.assertRedirects(r, "https://pay.khalti.com/?pidx=PIDX1", fetch_redirect_response=False)
        order = PaymentOrder.objects.get(pidx="PIDX1")
        self.assertEqual(order.subtotal, Decimal("11000"))
        self.assertEqual(order.discount, Decimal("1100"))
        self.assertEqual(order.total_amount, Decimal("9900"))
        self.assertEqual(post.call_args.kwargs["json"]["amount"], 990000)

        lookup = mock.Mock(status_code=200)
        lookup.json.return_value = {"status": "Completed", "total_amount": 990000, "transaction_id": "T1"}
        lookup.raise_for_status.return_value = None
        with mock.patch("ticket.payments.requests.post", return_value=lookup):
            r = self.client.get(reverse("khalti_callback"), {"pidx": "PIDX1"})
            self.assertRedirects(r, order.get_absolute_url(), fetch_redirect_response=False)
            # second callback must not duplicate tickets
            self.client.get(reverse("khalti_callback"), {"pidx": "PIDX1"})
        order.refresh_from_db()
        self.assertEqual(order.status, "paid")
        self.assertEqual(order.tickets.count(), 3)
        self.assertTrue(all(t.ticket_number.startswith("EVT-") for t in order.tickets.all()))
        self.vip.refresh_from_db()
        self.gold.refresh_from_db()
        self.assertEqual((self.vip.limit, self.vip.sold), (4, 1))
        self.assertEqual((self.gold.limit, self.gold.sold), (98, 2))
        self.assertEqual(CartItem.objects.filter(cart=cart).count(), 0)
        coupon = Coupon.objects.get(code="ROCK10")
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        kinds = [a.get_content_type() if hasattr(a, "get_content_type") else a[2] for a in msg.attachments]
        self.assertIn("application/pdf", kinds)       # the tickets PDF
        self.assertIn("image/png", kinds)             # logo embedded for the HTML version
        html = msg.alternatives[0][0]
        self.assertIn('src="cid:meroticket-logo"', html)
        self.assertIn("Booking confirmed", html)
        self.assertTrue(Notification.objects.filter(user=self.user, title__startswith="Booking confirmed").exists())

        r = self.client.get(order.get_absolute_url())
        self.assertContains(r, "Booking confirmed")
        self.assertEqual(self.client.get(reverse("order_pdf", args=[order.public_id])).status_code, 200)
        t = order.tickets.first()
        self.assertEqual(self.client.get(reverse("download_ticket_png", args=[t.id]))["Content-Type"], "image/png")
        self.assertEqual(self.client.get(reverse("bookings")).status_code, 200)

    def test_khalti_amount_mismatch_rejected(self):
        order = create_order(lines=[(self.gold, 1, self.gold.price)], name="R", phone="9800000000",
                             email="r@x.com")
        order.pidx = "P2"
        order.save()
        lookup = mock.Mock(status_code=200)
        lookup.json.return_value = {"status": "Completed", "total_amount": 100, "transaction_id": "T"}
        with mock.patch("ticket.payments.requests.post", return_value=lookup):
            self.client.get(reverse("khalti_callback"), {"pidx": "P2"})
        order.refresh_from_db()
        self.assertFalse(order.is_verified)
        self.assertEqual(order.tickets.count(), 0)

    def test_guest_buy_now_and_fonepay(self):
        r = self.client.post(reverse("cart_add"), {"qty_%d" % self.vip.pk: 2, "action": "buy"})
        self.assertRedirects(r, reverse("checkout") + "?direct=1", fetch_redirect_response=False)
        qr = mock.Mock(status_code=200)
        qr.json.return_value = {"qrMessage": "QRDATA", "thirdpartyQrWebSocketUrl": "wss://x", "success": True}
        with mock.patch("ticket.payments.requests.post", return_value=qr):
            r = self.client.post(reverse("checkout") + "?direct=1", {
                "direct": "1", "name": "Guest", "email": "g@x.com", "phone": "9711111111",
                "payment_method": "fonepay", "agree": "on"})
            order = PaymentOrder.objects.get(email="g@x.com")
            self.assertRedirects(r, reverse("order_pay_fonepay", args=[order.public_id]),
                                 fetch_redirect_response=False)
            self.assertContains(self.client.get(r.url), "QRDATA")

        status = mock.Mock(status_code=200)
        status.json.return_value = {"paymentStatus": "success", "fonepayBatchId": "B1"}
        url = reverse("order_fonepay_status", args=[order.public_id])
        with mock.patch("ticket.payments.requests.post", return_value=status):
            d = self.client.post(url).json()
            self.client.post(url)
        self.assertEqual(d["status"], "success")
        order.refresh_from_db()
        self.assertEqual(order.tickets.count(), 2)
        self.assertIsNone(order.user)

    def test_seats_are_held_during_payment(self):
        r = self.client.post(reverse("cart_add"), {"qty_%d" % self.vip.pk: 6, "action": "buy"})
        r = self.client.get(r.url)
        self.assertRedirects(r, reverse("event_list"), fetch_redirect_response=False)
        order = create_order(lines=[(self.vip, 5, self.vip.price)], name="A", phone="9800000000", email="a@x.com")
        self.vip.refresh_from_db()
        self.assertEqual(self.vip.limit, 0)  # held for this buyer
        from .services import OrderError
        with self.assertRaises(OrderError):  # nobody else can grab them meanwhile
            create_order(lines=[(self.vip, 1, self.vip.price)], name="B", phone="9800000000", email="b@x.com")
        result, tickets = finalize_order(order.pk, "T", {})
        self.assertEqual((result, len(tickets)), ("ok", 5))
        self.vip.refresh_from_db()
        self.assertEqual((self.vip.limit, self.vip.sold), (0, 5))

    def test_legacy_buy_link(self):
        r = self.client.get(reverse("buy_ticket", args=[self.gold.pk]) + "?qty=abc")
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.client.get(r.url).status_code, 200)


class WishlistReviewRefundTests(Base):
    def test_wishlist_and_move_to_cart(self):
        self.login()
        self.client.post(reverse("wishlist_toggle", args=[self.event.pk]))
        self.assertTrue(Wishlist.objects.filter(user=self.user).exists())
        self.assertEqual(self.client.get(reverse("wishlist")).status_code, 200)
        self.client.post(reverse("wishlist_move_to_cart", args=[self.event.pk]))
        self.assertFalse(Wishlist.objects.filter(user=self.user).exists())
        self.assertEqual(CartItem.objects.filter(cart__user=self.user).count(), 1)

    def test_review_requires_ticket(self):
        self.login()
        self.client.post(self.event.get_absolute_url(), {"rating": 5, "comment": "Great"})
        self.assertFalse(Review.objects.exists())
        self.make_paid_order()
        self.client.post(self.event.get_absolute_url(), {"rating": 4, "comment": "Great"})
        self.assertEqual(Review.objects.get().rating, 4)

    def test_refund_flow(self):
        self.login()
        self.event.refund_policy = Event.REFUND_UNTIL_START  # events default to "no refunds"
        self.event.save()
        order, tickets = self.make_paid_order(qty=2)
        self.client.post(reverse("refund_request", args=[order.public_id]), {
            "reason": "Cannot attend, sorry", "payout_method": "esewa", "account_name": "Ram",
            "account_number": "9800000000"})
        refund = RefundRequest.objects.get()
        admin = User.objects.create_superuser("admin", "admin@x.com", "pw")
        self.client.force_login(admin)
        self.assertEqual(self.client.get(reverse("panel_dashboard")).status_code, 200)
        self.client.post(reverse("panel_action", args=["refund", refund.pk, "approve"]))
        order.refresh_from_db()
        self.gold.refresh_from_db()
        self.assertEqual(order.status, "refunded")
        self.assertEqual(self.gold.limit, 100)
        self.assertTrue(all(t.status == "CANCELLED" for t in order.tickets.all()))


class ScannerTests(Base):
    def verify(self, payload):
        return self.client.post(reverse("verify_ticket"), json.dumps({"qr_data": payload}),
                                content_type="application/json").json()

    def test_scan_valid_then_used(self):
        _, tickets = self.make_paid_order(qty=1)
        t = tickets[0]
        staff = User.objects.create_user("gate", password="pw", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse("scanner_page")).status_code, 200)
        self.assertEqual(self.verify(t.qr_payload)["status"], "valid")
        self.assertEqual(self.verify(t.qr_payload)["status"], "used")
        self.assertEqual(self.verify("TICKET:not-a-uuid:x")["status"], "invalid")
        self.assertEqual(self.verify("garbage")["status"], "invalid")

    def test_too_early_and_customer_blocked(self):
        _, tickets = self.make_paid_order(qty=1)
        TicketType.objects.filter(pk=self.gold.pk).update(valid_from=timezone.now() + timedelta(days=1))
        self.login()
        self.assertEqual(self.client.get(reverse("scanner_page")).status_code, 403)
        staff = User.objects.create_user("gate", password="pw", is_staff=True)
        self.client.force_login(staff)
        d = self.verify(tickets[0].qr_payload)
        self.assertEqual(d["status"], "too_early")
        self.assertIn("valid_from", d)


class OrganizerTests(Base):
    def test_full_organizer_flow(self):
        self.login()
        self.client.post(reverse("organizer_apply"), {"company_name": "Rockers Pvt", "contact_no": "9800000001",
                                                      "pan_number": "123", "address": "KTM"})
        org = Organizer.objects.get()
        self.assertFalse(org.approved)
        self.assertContains(self.client.get(reverse("organizer_dashboard")), "under review")

        admin = User.objects.create_superuser("admin", "admin@x.com", "pw")
        self.client.force_login(admin)
        self.client.post(reverse("panel_action", args=["organizer", org.pk, "approve"]))
        org.refresh_from_db()
        self.assertTrue(org.approved)

        self.login()
        fmt = "%Y-%m-%dT%H:%M"
        start = timezone.localtime(timezone.now() + timedelta(days=5))
        from django.core.files.uploadedfile import SimpleUploadedFile
        from io import BytesIO
        from PIL import Image
        buf = BytesIO()
        Image.new("RGB", (10, 10)).save(buf, "PNG")
        data = {
            "name": "Comedy Night", "category": self.cat.pk, "description": "Laughs", "date": start.strftime(fmt),
            "location": "Pokhara", "city": "Pokhara",
            "image": SimpleUploadedFile("b.png", buf.getvalue(), content_type="image/png"),
            "tt-TOTAL_FORMS": "1", "tt-INITIAL_FORMS": "0", "tt-MIN_NUM_FORMS": "1", "tt-MAX_NUM_FORMS": "1000",
            "tt-0-name": "Regular", "tt-0-price": "500", "tt-0-limit": "50", "tt-0-max_per_order": "10",
            "tt-0-valid_from": start.strftime(fmt), "tt-0-valid_until": (start + timedelta(hours=5)).strftime(fmt),
            "tt-0-active": "on", "submit": "1",
        }
        r = self.client.post(reverse("organizer_event_create"), data)
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.context["form"].errors)
        ev = Event.objects.get(name="Comedy Night")
        self.assertEqual(ev.status, Event.STATUS_PENDING)
        self.assertEqual(ev.ticket_types.count(), 1)
        # pending events are previewable by the organizer only
        self.assertEqual(self.client.get(ev.get_absolute_url()).status_code, 200)

        for name in ["organizer_dashboard", "organizer_events", "organizer_reports"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.assertEqual(self.client.get(reverse("organizer_attendees", args=[ev.pk]) + "?export=csv")["Content-Type"],
                         "text/csv")
        # cannot manage someone else's event
        self.assertEqual(self.client.get(reverse("organizer_event_edit", args=[self.event.pk])).status_code, 404)

    def test_cancel_event_notifies(self):
        order, _ = self.make_paid_order(qty=1)
        org = Organizer.objects.create(user=User.objects.create_user("o", "o@x.com", "pw"), company_name="O",
                                       approved=True)
        self.event.organizer = org
        self.event.save()
        self.client.force_login(org.user)
        self.client.post(reverse("organizer_event_cancel", args=[self.event.pk]), {"confirm": "on", "reason": "Rain"})
        self.event.refresh_from_db()
        self.assertEqual(self.event.status, Event.STATUS_CANCELLED)
        self.assertTrue(Notification.objects.filter(user=self.user, title__startswith="Event cancelled").exists())
        self.assertTrue(order.can_request_refund)


class ReminderTests(Base):
    def test_reminder_command(self):
        self.make_paid_order(qty=1)
        self.event.date = timezone.now() + timedelta(hours=5)
        self.event.save()
        call_command("send_event_reminders", stdout=StringIO())
        self.event.refresh_from_db()
        self.assertTrue(self.event.reminder_sent)
        self.assertTrue(Notification.objects.filter(title__startswith="Reminder").exists())


class DesignFlowTests(Base):
    def test_checkout_then_payment_step(self):
        self.client.post(reverse("cart_add"), {"qty_%d" % self.gold.pk: 1, "action": "buy"})
        r = self.client.post(reverse("checkout") + "?direct=1", {"direct": "1", "name": "G", "email": "g@x.com",
                                                                 "phone": "9800000009", "agree": "on"})
        order = PaymentOrder.objects.get(email="g@x.com")
        self.assertRedirects(r, reverse("order_pay", args=[order.public_id]), fetch_redirect_response=False)
        page = self.client.get(r.url)
        self.assertContains(page, "SELECT PAYMENT METHOD")
        fake = mock.Mock(status_code=200)
        fake.json.return_value = {"pidx": "PX", "payment_url": "https://test-pay.khalti.com/?pidx=PX"}
        with mock.patch("ticket.payments.requests.post", return_value=fake):
            r = self.client.post(reverse("order_pay", args=[order.public_id]), {"method": "khalti"})
        self.assertEqual(r.url, "https://test-pay.khalti.com/?pidx=PX")

    def test_write_site_review(self):
        from .models import Testimonial
        r = self.client.post(reverse("testimonials"), {"name": "X", "rating": 5, "quote": "Great platform!!"})
        self.assertFalse(Testimonial.objects.exists())
        self.login()
        self.client.post(reverse("testimonials"), {"name": "Ram", "rating": 5, "quote": "Great platform!!"})
        t = Testimonial.objects.get()
        self.assertFalse(t.active)
        self.assertEqual(t.user, self.user)



def khalti_resp(status, amount_paisa=None, txn="TXN1"):
    m = mock.Mock(status_code=200)
    m.json.return_value = {"status": status, "total_amount": amount_paisa, "transaction_id": txn}
    m.raise_for_status.return_value = None
    return m


class PaymentSafetyTests(Base):
    """Every way money can arrive without tickets must end in tickets or a flagged refund."""

    def khalti_order(self, qty=1, pidx="PX1"):
        from .services import log_payment
        order = create_order(lines=[(self.gold, qty, self.gold.price)], name="Ram", phone="9800000000",
                             email="ram@example.com", user=self.user)
        order.pidx = pidx
        order.payment_method = "khalti"
        order.save()
        log_payment(order, "khalti", "initiate", pidx, "initiated")
        return order

    def test_closed_browser_is_recovered_by_reconcile(self):
        order = self.khalti_order(qty=2)
        with mock.patch("ticket.payments.requests.post", return_value=khalti_resp("Completed", 600000)):
            call_command("reconcile_payments", stdout=StringIO())
        order.refresh_from_db()
        self.assertTrue(order.is_verified)
        self.assertEqual(order.tickets.count(), 2)

    def test_dry_run_changes_nothing(self):
        order = self.khalti_order()
        out = StringIO()
        with mock.patch("ticket.payments.requests.post", return_value=khalti_resp("Completed", 300000)):
            call_command("reconcile_payments", "--dry-run", "--days", "30", stdout=out)
        order.refresh_from_db()
        self.assertFalse(order.is_verified)
        self.assertIn("would be fixed", out.getvalue())

    def test_customer_returning_to_payment_page_gets_tickets(self):
        order = self.khalti_order()
        with mock.patch("ticket.payments.requests.post", return_value=khalti_resp("Completed", 300000)):
            r = self.client.get(reverse("order_pay", args=[order.public_id]))
        self.assertRedirects(r, order.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(order.tickets.count(), 1)

    def test_pending_bank_payment_blocks_paying_twice(self):
        order = self.khalti_order()
        with mock.patch("ticket.payments.requests.post", return_value=khalti_resp("Pending")):
            r = self.client.get(reverse("khalti_callback"), {"pidx": "PX1"})
            self.assertRedirects(r, reverse("order_pay", args=[order.public_id]), fetch_redirect_response=False)
            page = self.client.get(r.url)
            self.assertContains(page, "do not pay again")
            r = self.client.post(reverse("order_pay", args=[order.public_id]), {"method": "khalti"})
        self.assertRedirects(r, reverse("order_pay", args=[order.public_id]), fetch_redirect_response=False)
        self.assertEqual(order.payment_logs.filter(event="initiate").count(), 1)  # no second payment started

    def test_gateway_down_at_callback_then_recovered(self):
        import requests as rq
        order = self.khalti_order()
        with mock.patch("ticket.payments.requests.post", side_effect=rq.ConnectionError("down")):
            self.client.get(reverse("khalti_callback"), {"pidx": "PX1"})
        self.assertEqual(order.tickets.count(), 0)
        with mock.patch("ticket.payments.requests.post", return_value=khalti_resp("Completed", 300000)):
            call_command("reconcile_payments", stdout=StringIO())
        self.assertEqual(order.tickets.count(), 1)

    def test_payment_from_an_earlier_khalti_attempt_is_found(self):
        order = self.khalti_order(pidx="OLD")
        order.pidx = "NEW"  # customer retried; old pidx overwritten on the order
        order.save()
        responses = {"OLD": khalti_resp("Completed", 300000, "T-OLD"), "NEW": khalti_resp("Initiated")}

        def fake_post(url, json=None, **kw):
            return responses.get(json.get("pidx"), khalti_resp("Initiated"))
        with mock.patch("ticket.payments.requests.post", side_effect=fake_post):
            call_command("reconcile_payments", stdout=StringIO())
        order.refresh_from_db()
        self.assertTrue(order.is_verified)
        self.assertEqual(order.transaction_id, "T-OLD")

    def test_duplicate_payment_is_flagged_for_refund(self):
        from .reconcile import record_gateway_success
        order, _ = self.make_paid_order(qty=1)
        res = record_gateway_success(order, "fonepay", "FP-999", {}, paid_amount=order.amount_due)
        order.refresh_from_db()
        self.assertEqual(res, "flagged")
        self.assertTrue(order.needs_attention)
        self.assertIn("DUPLICATE", order.attention_reason)
        self.assertEqual(order.tickets.count(), 1)

    def test_wrong_amount_is_flagged(self):
        order = self.khalti_order()
        with mock.patch("ticket.payments.requests.post", return_value=khalti_resp("Completed", 100)):
            self.client.get(reverse("khalti_callback"), {"pidx": "PX1"})
        order.refresh_from_db()
        self.assertFalse(order.is_verified)
        self.assertTrue(order.needs_attention)

    def test_paid_after_seats_ran_out_still_gets_tickets(self):
        from .services import release_hold
        order = create_order(lines=[(self.vip, 3, self.vip.price)], name="A", phone="9800000000", email="a@x.com")
        release_hold(order)                       # hold expired
        TicketType.objects.filter(pk=self.vip.pk).update(limit=1)  # others bought seats meanwhile
        result, tickets = finalize_order(order.pk, "T", {}, payment_method="khalti")
        order.refresh_from_db()
        self.assertEqual((result, len(tickets)), ("ok", 3))
        self.assertTrue(order.needs_attention)
        self.vip.refresh_from_db()
        self.assertEqual(self.vip.limit, 0)

    def test_paid_after_event_ended_is_flagged_not_issued(self):
        order = self.khalti_order()
        Event.objects.filter(pk=self.event.pk).update(date=timezone.now() - timedelta(days=2))
        with mock.patch("ticket.payments.requests.post", return_value=khalti_resp("Completed", 300000)):
            call_command("reconcile_payments", stdout=StringIO())
        order.refresh_from_db()
        self.assertFalse(order.is_verified)
        self.assertTrue(order.needs_attention)
        self.assertEqual(order.status, "failed")

    def test_issue_error_is_flagged_and_retry_works(self):
        from .services import retry_issue
        order = self.khalti_order()
        with mock.patch("ticket.services.TicketCounter.next_number", side_effect=RuntimeError("db hiccup")), \
                mock.patch("ticket.payments.requests.post", return_value=khalti_resp("Completed", 300000)):
            self.client.get(reverse("khalti_callback"), {"pidx": "PX1"})
        order.refresh_from_db()
        self.assertFalse(order.is_verified)
        self.assertTrue(order.needs_attention)
        self.assertIn("Issued 1 ticket", retry_issue(order))
        self.assertEqual(order.tickets.count(), 1)

    def test_abandoned_orders_release_seats(self):
        from .reconcile import release_unattempted_holds
        order = create_order(lines=[(self.gold, 4, self.gold.price)], name="A", phone="9800000000", email="a@x.com")
        PaymentOrder.objects.filter(pk=order.pk).update(hold_expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(release_unattempted_holds(), 1)
        self.gold.refresh_from_db()
        self.assertEqual(self.gold.limit, 100)

    def test_find_booking_and_admin_panel(self):
        order, _ = self.make_paid_order(qty=1)
        with self.settings(FIND_BOOKING_ASYNC=False):
            r = self.client.post(reverse("find_booking"), {"contact": "RAM@example.com"})
        self.assertNotContains(r, order.purchase_order_id)          # never shown directly
        link = re.search(r"http://testserver(/find-booking/open/\S+)", mail.outbox[-1].body).group(1)
        self.assertContains(self.client.get(link), order.purchase_order_id)
        admin = User.objects.create_superuser("adm", "adm@x.com", "pw")
        self.client.force_login(admin)
        from .services import flag_attention
        flag_attention(order, "test issue")
        self.assertContains(self.client.get(reverse("panel_dashboard")), "test issue")
        with mock.patch("ticket.payments.requests.post", return_value=khalti_resp("Initiated")):
            r = self.client.post(reverse("panel_action", args=["payments", 0, "reconcile"]))
        self.assertEqual(r.status_code, 302)
        self.client.post(reverse("panel_action", args=["order", order.pk, "resolve"]), {"note": "refunded"})
        order.refresh_from_db()
        self.assertFalse(order.needs_attention)


@override_settings(FIND_BOOKING_ASYNC=False)
class FindBookingTests(Base):
    """Email/phone are not secret, so they only trigger an emailed link; the payment transaction ID
    (only the payer has it) opens the booking directly."""

    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        cache.clear()
        self.order, _ = self.make_paid_order(qty=1)          # email ram@example.com, phone 9800000000, txn TX1

    def ask(self, contact):
        mail.outbox.clear()
        return self.client.post(reverse("find_booking"), {"contact": contact})

    def link(self):
        return re.search(r"http://testserver(/find-booking/open/\S+)", mail.outbox[-1].body).group(1)

    def test_friend_who_knows_email_and_phone_sees_nothing(self):
        for contact in ("ram@example.com", "98-0000-0000"):
            r = self.ask(contact)
            self.assertContains(r, "Check your email")
            self.assertNotContains(r, self.order.purchase_order_id)
            self.assertNotContains(r, self.order.get_absolute_url())
            self.assertEqual(mail.outbox[-1].to, ["ram@example.com"])   # link goes to the owner's inbox only

    def test_unknown_contact_gets_the_same_answer_and_no_email(self):
        r = self.ask("nobody@example.com")
        self.assertContains(r, "Check your email")
        self.assertEqual(len(mail.outbox), 0)

    def test_emailed_link_opens_bookings_and_expires(self):
        self.ask("RAM@example.com")
        link = self.link()
        r = self.client.get(link)
        self.assertContains(r, self.order.purchase_order_id)
        self.assertContains(r, self.order.get_absolute_url())
        with mock.patch("ticket.views.booking.FIND_LINK_MAX_AGE", -1):
            r = self.client.get(link, follow=True)
        self.assertContains(r, "expired")
        r = self.client.get(link[:-3] + "xyz/", follow=True)                 # tampered
        self.assertContains(r, "not valid")

    def test_transaction_id_and_amount_open_the_booking(self):
        r = self.client.post(reverse("find_booking"), {"mode": "txn", "txn": " tx1 ", "amount": "Rs 3,000"})
        self.assertRedirects(r, self.order.get_absolute_url(), fetch_redirect_response=False)

    def test_transaction_id_with_wrong_amount_is_refused(self):
        r = self.client.post(reverse("find_booking"), {"mode": "txn", "txn": "TX1", "amount": "500"})
        self.assertContains(r, "No paid booking matches")
        self.assertNotContains(r, self.order.get_absolute_url())

    def test_transaction_id_logged_by_gateway_also_works(self):
        from .services import log_payment
        log_payment(self.order, "fonepay", "confirmed", "FP-TRACE-778", "paid")
        r = self.client.post(reverse("find_booking"), {"mode": "txn", "txn": "FP-TRACE-778", "amount": "3000"})
        self.assertRedirects(r, self.order.get_absolute_url(), fetch_redirect_response=False)

    def test_transaction_id_guessing_is_limited(self):
        for i in range(10):
            self.client.post(reverse("find_booking"), {"mode": "txn", "txn": f"GUESS{i}", "amount": "3000"})
        r = self.client.post(reverse("find_booking"), {"mode": "txn", "txn": "TX1", "amount": "3000"})
        self.assertContains(r, "Too many attempts")                        # even the right one, once blocked

    def test_owner_inbox_is_not_flooded(self):
        for _ in range(5):
            self.ask("ram@example.com")
        self.ask("ram@example.com")
        self.assertEqual(len(mail.outbox), 0)                              # 3 per hour per email

    # --- Only upcoming events -----------------------------------------------------------------
    def _event_order(self, name, start, end=None):
        ev = Event.objects.create(name=name, image="event_images/x.jpg", date=start, end_date=end,
                                  location="Kathmandu", category=self.cat, status=Event.STATUS_APPROVED)
        tt = TicketType.objects.create(event=ev, name="GA", price=Decimal("700"), limit=10,
                                       valid_from=start - timedelta(days=30), valid_until=start + timedelta(days=1))
        order = create_order(lines=[(tt, 1, tt.price)], name="Ram", phone="9800000000",
                             email="ram@example.com", user=self.user)
        finalize_order(order.pk, f"TX-{ev.pk}", {}, payment_method="khalti")
        return ev, PaymentOrder.objects.get(pk=order.pk)

    def test_past_event_bookings_are_hidden(self):
        now = timezone.now()
        _, past = self._event_order("Old Show", now - timedelta(days=30), now - timedelta(days=30, hours=-3))
        _, today = self._event_order("Tonight Show", now - timedelta(hours=2))          # started, no end time
        self.ask("ram@example.com")
        r = self.client.get(self.link())
        self.assertContains(r, self.order.purchase_order_id)            # Rock Night, in 10 days
        self.assertContains(r, today.purchase_order_id)                 # still on: people are at the gate
        self.assertNotContains(r, past.purchase_order_id)
        self.assertNotContains(r, "Old Show")

    def test_only_past_bookings_means_no_email(self):
        now = timezone.now()
        _, past = self._event_order("Old Show", now - timedelta(days=30))
        PaymentOrder.objects.filter(pk=self.order.pk).update(email="other@example.com")
        r = self.ask("ram@example.com")
        self.assertContains(r, "Check your email")                     # same answer as always
        self.assertEqual(len(mail.outbox), 0)

    def test_choose_one_event(self):
        ev2, other = self._event_order("Jazz Eve", timezone.now() + timedelta(days=3))
        r = self.client.get(reverse("find_booking"))
        self.assertContains(r, "All my upcoming events")
        self.assertContains(r, "Jazz Eve")
        mail.outbox.clear()
        self.client.post(reverse("find_booking"), {"contact": "9800000000", "event": ev2.pk})
        self.assertIn("for Jazz Eve", mail.outbox[-1].body)
        r = self.client.get(self.link())
        self.assertContains(r, other.purchase_order_id)
        self.assertNotContains(r, self.order.purchase_order_id)          # Rock Night not listed

    def test_past_or_unknown_event_cannot_be_chosen(self):
        past, _ = self._event_order("Old Show", timezone.now() - timedelta(days=30))
        self.assertNotContains(self.client.get(reverse("find_booking")), "Old Show")
        for bad in (past.pk, 99999, "abc"):
            mail.outbox.clear()
            r = self.client.post(reverse("find_booking"), {"contact": "ram@example.com", "event": bad})
            self.assertContains(r, "Choose an upcoming event")
            self.assertEqual(len(mail.outbox), 0)


class ScannerManualEntryTests(Base):
    def test_manual_ticket_number(self):
        _, tickets = self.make_paid_order(qty=1)
        staff = User.objects.create_user("gate2", password="pw", is_staff=True)
        self.client.force_login(staff)
        page = self.client.get(reverse("scanner_page"))
        self.assertContains(page, "Take a photo of the QR code")
        num = tickets[0].ticket_number.lower().replace("-0000", "-")  # sloppy typing still works
        post = lambda v: self.client.post(reverse("verify_ticket"), json.dumps({"qr_data": v}),
                                          content_type="application/json").json()
        self.assertEqual(post(num)["status"], "valid")
        self.assertEqual(post(tickets[0].ticket_number)["status"], "used")
        self.assertEqual(post("EVT-2026-999999")["status"], "invalid")


@override_settings(GOOGLE_CLIENT_ID="cid", GOOGLE_CLIENT_SECRET="secret")
class GoogleLoginTests(TestCase):
    def _resp(self, payload):
        r = mock.Mock()
        r.json.return_value = payload
        r.raise_for_status.return_value = None
        return r

    def _start(self, next_url="/events/"):
        r = self.client.get(reverse("google_login"), {"next": next_url})
        self.assertEqual(r.status_code, 302)
        self.assertIn("accounts.google.com", r.url)
        return self.client.session["google_oauth_state"]

    def _callback(self, state, userinfo):
        with mock.patch("ticket.views.google_auth.requests.post", return_value=self._resp({"access_token": "t"})), \
             mock.patch("ticket.views.google_auth.requests.get", return_value=self._resp(userinfo)):
            return self.client.get(reverse("google_callback"), {"code": "c", "state": state})

    def test_button_shown_on_login_page(self):
        self.assertContains(self.client.get(reverse("login")), "Continue with Google")

    def test_new_user_is_created_and_logged_in(self):
        state = self._start()
        r = self._callback(state, {"email": "New@Gmail.com", "email_verified": True,
                                   "given_name": "Ram", "family_name": "Thapa"})
        self.assertRedirects(r, "/events/", fetch_redirect_response=False)
        user = User.objects.get(email="new@gmail.com")
        self.assertEqual(user.first_name, "Ram")
        self.assertFalse(user.has_usable_password())
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)
        self.assertEqual(self.client.session.get_expiry_age(), 8 * 60)   # same inactivity limit as password login

    def test_existing_user_matched_by_email(self):
        user = User.objects.create_user("old@gmail.com", "old@gmail.com", "pw12345678!")
        self._callback(self._start(), {"email": "OLD@gmail.com", "email_verified": True})
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)
        self.assertEqual(User.objects.count(), 1)

    def test_google_verifies_email_and_removes_unproven_password(self):
        # Someone pre-registered the victim's email with a password they know.
        squatter = User.objects.create_user("victim@gmail.com", "victim@gmail.com", "attacker-pw-123!")
        other = Client()
        other.force_login(squatter)  # the attacker's session
        self._callback(self._start(), {"email": "victim@gmail.com", "email_verified": True})
        squatter.refresh_from_db()
        self.assertTrue(squatter.profile.email_verified)
        self.assertFalse(squatter.has_usable_password())
        self.assertFalse(self.client.login(username="victim@gmail.com", password="attacker-pw-123!"))
        self.assertEqual(other.get(reverse("profile")).status_code, 302)  # attacker signed out

    def test_google_keeps_password_of_verified_account(self):
        user = User.objects.create_user("ok@gmail.com", "ok@gmail.com", "pw12345678!")
        user.profile.email_verified = True
        user.profile.save()
        self._callback(self._start(), {"email": "ok@gmail.com", "email_verified": True})
        user.refresh_from_db()
        self.assertTrue(user.check_password("pw12345678!"))

    def test_google_keeps_password_of_superuser(self):
        # An admin made with createsuperuser never confirms the email; Google must not wipe its password.
        admin = User.objects.create_superuser("boss", "boss@gmail.com", "Admin-pass-123!")
        self._callback(self._start(), {"email": "boss@gmail.com", "email_verified": True})
        admin.refresh_from_db()
        self.assertEqual(int(self.client.session["_auth_user_id"]), admin.pk)
        self.assertTrue(admin.check_password("Admin-pass-123!"))
        self.assertTrue(admin.profile.email_verified)
        self.assertTrue(Client().login(username="boss", password="Admin-pass-123!"))

    def test_google_only_account_sets_password_in_settings(self):
        self._callback(self._start(), {"email": "gonly@gmail.com", "email_verified": True})
        user = User.objects.get(email="gonly@gmail.com")
        self.assertFalse(user.has_usable_password())
        r = self.client.get(reverse("account_settings"))
        self.assertContains(r, "Set a password")
        self.assertNotContains(r, 'name="old_password"')
        self.client.post(reverse("account_settings"), {"new_password1": "New-pass-2027!", "new_password2": "New-pass-2027!"})
        user.refresh_from_db()
        self.assertTrue(user.check_password("New-pass-2027!"))
        self.assertIn("_auth_user_id", self.client.session)              # still signed in
        self.assertContains(self.client.get(reverse("account_settings")), 'name="old_password"')  # now a normal change form

    def test_bad_state_rejected(self):
        self._start()
        r = self._callback("wrong", {"email": "x@gmail.com", "email_verified": True})
        self.assertRedirects(r, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_unverified_email_rejected(self):
        self._callback(self._start(), {"email": "x@gmail.com", "email_verified": False})
        self.assertFalse(User.objects.filter(email="x@gmail.com").exists())

    @override_settings(GOOGLE_CLIENT_ID="", GOOGLE_CLIENT_SECRET="")
    def test_button_hidden_when_not_configured(self):
        self.assertNotContains(self.client.get(reverse("login")), "Continue with Google")


# ---------------------------------------------------------------------------
# FonePay v2 (Checkout Intent Flow)
# ---------------------------------------------------------------------------
# Sample key + signature published in FonePay's "Checkout Intent Flow v1.9" PDF (section 9.2).
FONEPAY_SAMPLE_KEY = "MIIEvAIBADANBgkqhkiG9w0BAQEFAASCBKYwggSiAgEAAoIBAQCZ8er5XOzlVkQC0BykjWkmv6k8XLL64DLK9ahoUc0hvDFWV1S14RMvE8op9nZuvf0CQANaOcXmFZzV/1QAGbWWy02ArsmoZZoYytycXjhFkwKh5TNLRUcXGSa2zoP+aMMOiwHO6uOBDSUoDrn9NOyoDPp7z29xY8KOoMdvab+kd5m0Z3+V32qpo6t96T9VhcHc4IuE6BQo0BvrehEVU3d39BljWFA1dqq/618wMZLbOK1WIKwq2e6Caa3qqq/7CtnFF7XCUB/D9U/N/NIxmfsq4XCVPdpYZ3MouTcsijRYYGtsbgS31di/hIDG1tXJkR8+eXia9HZw+spgruRCH4i/AgMBAAECggEAWGbFakDkgKXTFFJxwES8N1YkVtdcqBgK0uXSuWUQCOlK46vupysCmywgEYzIYbuUCLC9vBgk/oU2tOSUViJtVpSUgurcPmlp3gbQPLMWWU2cW1+E3xp/QlJdGujofzWlnTpR5YKY9kiYJ7KdNzwnEjGxvVtXQaPp24GURPRS6pwlTadRceOMFWRSCWpuHg2k5fKTHuxu/2dRnXvdaOlICXZUjYPlQNQVvee3LQfyLleDF5E3HZDZ8v56KEBGPv8dHErEK2jVqwtTzoYe8yMwjkf9w5MqsJiaZloon8LfhZGgs6T277pzz1DkH+xGdkx/uMN5Ma2ZKoZxKpTsnjuVEQKBgQDkqg0ORzhy7rTmp4b5Z24OIMzIjTI/zCXxFoiUfLHSL1M6br7mfhGPSNZ3TIAvJ+5wUJd8iTf9GtH5+8f9aRf8LeclxLXIn822Kq2rFfO0f5FSfVypA9U2pfN6Wl4EG1geHbfJe/aEiQzCRir4x0jUkhDXP4FoT7tt/Be8+urmJQKBgQCsWTA7uUCGO7ZTqVzZGkTLliacR3pPNrSU44R6yBD+arEu0POsz1gAhyOQeVnOwQFxgFR6CzuOoqzLw39FV8CHA6I9h/8yzckAMPnCcCk8ttGe3WnyDnGXhRhTP7iig9nMmSHF0gglcPoUxzkCeO+roC78xeohrdPmOp6IWoJkEwKBgEaNhXu7U9p6doyYchfv5tArJKRYlIGEvsw1VKzkEIW2nmpwEyzRBx/7rFig3QgvvO0goK0HNaQ9qz4DhsBUtdbUXvaTTDd7vyAO6QjZvBkcJz2ZeoaXrSiwaYB983Y27ahVKQjc28Im+y3SMp4R9xHHg7S2XnpN55nW54gir2mVAoGAH76Bss5pQxAmgfxU3KwI9dKfI/PKZGK4GiBZ21+UObgfEHduGmtKUzaQ52BimUFVablwVdZRzvDJkPJeM8B49qVFsb2l1I6wsfdTWWvdPJCTxYYUqH/ejkD2fQbklBJjAFtILC6GT5ciiMc1Ce6KfnsPjIFLoY5p1CMB5i19jL8CgYA2zJDGiehQz7q8M5GvoIydxAF/maaytcDVklaA7VlAJl5kMqm2zR7ckSAdFwQwT1Q/opxrPNGlwKYkjTg7oEHqoa4fghEwIDPCyX8JjmwKo2uEjPM8LwTwrwF++CmAJhtDlXlxgx5X5GM+PYqcBGOq0eqFrol/36v6d72Xx/5ITg=="
FONEPAY_SAMPLE_SIGNATURE = "fHW33XDUG5YxxSjjBRGaTqV0r4bULleKTOh57U/5y2UXN6wIhGQlU81CqZMtoNnYB6HP6EoCnpWhR/Qwl9wCqGmdCkWiv7IF2+7zm2vIH5cdTxM9u6hs5hrN1+Bah8h5CD5suViNmxBI5GGWodxAzE9Wz51dMyFRquzP3tEc/rFjOH+NNlPn9iQzaAr1Rwm4J/+CiZRHj6oflbMwXAK8nhmnoNJUDtyv5ZkDF/eGquysNONoFjY89EJY2GHJL4jjicxJOz91r9k/pjgCMxI+cfoJIho/r69RHX2SmiFmvuf9OLkKgybQYGrDUjpwBuDm4SN9KZxRqq1FBdQTbCETVg=="

FONEPAY_V2 = dict(FONEPAY_API_VERSION="v2", FONEPAY_TERMINAL_ID="4271420000001762",
                  FONEPAY_PRIVATE_KEY=FONEPAY_SAMPLE_KEY, FONEPAY_PRIVATE_KEY_FILE="",
                  FONEPAY_USERNAME="esewa", FONEPAY_PASSWORD="password",
                  FONEPAY_API_BASE="https://uat.example/api", FONEPAY_V2_PAYMENT_MODE="QR",
                  FONEPAY_TOKEN_TTL=60)


def _resp(data, status=200):
    r = mock.Mock(status_code=status)
    r.json.return_value = data
    r.text = json.dumps(data)
    r.raise_for_status = mock.Mock()
    return r


@override_settings(**FONEPAY_V2)
class FonepayV2Tests(Base):
    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        cache.clear()

    def test_signature_matches_fonepay_sample(self):
        from .fonepay_v2 import sign
        self.assertEqual(sign('{"username": "esewa","password": "password"}'), FONEPAY_SAMPLE_SIGNATURE)

    def _order(self):
        return create_order(lines=[(self.vip, 2, self.vip.price)], name="A", phone="9800000000", email="a@x.com")

    def test_intent_flow_end_to_end(self):
        order = self._order()
        login = _resp({"username": "esewa", "accessToken": "Bearer TOKEN123"})
        qr = _resp({"qrMessage": "QR PAYLOAD", "status": "Success", "prn": "x",
                    "websocketId": "ws://acquirer-websocket.fonepay.com/merchantEndPoint/abc/4271420000001762/Y"})
        banks = _resp({"bankDetails": [{"bankName": "Laxmi Sunrise", "bankCode": "LXBLNPKA", "bankIcon": "",
                                        "packageName": "com.lxblnpka.app", "intentScheme": "LXBLNPKA://payment"}]})
        with mock.patch("ticket.fonepay_v2.requests.post", return_value=login) as post,              mock.patch("ticket.fonepay_v2.requests.request", side_effect=[qr, banks]) as req:
            r = self.client.get(reverse("order_pay_fonepay", args=[order.public_id]))
        self.assertContains(r, "QR PAYLOAD")
        self.assertContains(r, "com.lxblnpka.app")
        self.assertTrue(post.call_args.args[0].endswith("/merchant/third-party/v2/login"))  # spec v1.10 path
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Basic ZXNld2E6cGFzc3dvcmQ=")
        qr_call = req.call_args_list[0]
        self.assertTrue(qr_call.args[1].endswith("/merchant/third-party/v2/generate-intent-qr"))
        self.assertEqual(qr_call.kwargs["headers"]["Authorization"], "Bearer TOKEN123")
        body = json.loads(qr_call.kwargs["data"])
        self.assertEqual(body["terminalId"], "4271420000001762")
        self.assertEqual(body["qrType"], "INTENT_QR")
        self.assertEqual(Decimal(str(body["amount"])), order.amount_due)
        self.assertTrue(body["referenceLabel"].isalnum())
        # the signature header is a valid RSA-SHA256 signature of the exact body
        from .fonepay_v2 import sign
        self.assertEqual(qr_call.kwargs["headers"]["signature"], sign(qr_call.kwargs["data"].decode()))
        self.assertEqual(req.call_args_list[1].kwargs["headers"]["paymentMode"], "INTENT")
        order.refresh_from_db()
        self.assertTrue(order.fonepay_request.websocket_url.startswith("ws://"))

        status = _resp({"prn": body["referenceLabel"], "paymentStatus": "success", "fonepayTraceId": 3301232,
                        "totalTransactionAmount": str(order.amount_due)})
        with mock.patch("ticket.fonepay_v2.requests.request", return_value=status) as req:
            d = self.client.post(reverse("order_fonepay_status", args=[order.public_id])).json()
        self.assertEqual(d["status"], "success")
        self.assertEqual(json.loads(req.call_args.kwargs["data"]),
                         {"terminalId": "4271420000001762", "referenceLabel": body["referenceLabel"]})
        order.refresh_from_db()
        self.assertEqual(order.tickets.count(), 2)
        self.assertEqual(order.transaction_id, "3301232")

    def test_qr_image_rendered_by_server_for_long_payload(self):
        # A real FonePay v2 payload is ~217 chars; qrcodejs crashed on it ("code length overflow"),
        # leaving the page without a QR. The server must draw it as an image instead.
        import base64, re
        payload = "00020101021226580011fonepay.com" + "0" * 186
        order = self._order()
        login = _resp({"accessToken": "Bearer T"})
        qr = _resp({"qrMessage": payload, "status": "Success", "websocketId": ""})
        with mock.patch("ticket.fonepay_v2.requests.post", return_value=login), \
             mock.patch("ticket.fonepay_v2.requests.request", side_effect=[qr, _resp({"bankDetails": []})]):
            r = self.client.get(reverse("order_pay_fonepay", args=[order.public_id]))
        html = r.content.decode()
        self.assertNotIn("qrcode.min.js", html)
        png = base64.b64decode(re.search(r'src="data:image/png;base64,([^"]+)"', html).group(1))
        self.assertTrue(png.startswith(b"\x89PNG"))

    def test_underpaid_amount_is_flagged_not_issued(self):
        order = self._order()
        login = _resp({"accessToken": "Bearer T"})
        qr = _resp({"qrMessage": "Q"})
        with mock.patch("ticket.fonepay_v2.requests.post", return_value=login),              mock.patch("ticket.fonepay_v2.requests.request", side_effect=[qr, _resp({"bankDetails": []})]):
            self.client.get(reverse("order_pay_fonepay", args=[order.public_id]))
        status = _resp({"paymentStatus": "success", "fonepayTraceId": 1, "totalTransactionAmount": "10.00"})
        with mock.patch("ticket.fonepay_v2.requests.request", return_value=status):
            self.client.post(reverse("order_fonepay_status", args=[order.public_id]))
        order.refresh_from_db()
        self.assertEqual(order.tickets.count(), 0)

    def test_expired_token_is_renewed(self):
        from . import fonepay_v2
        with mock.patch("ticket.fonepay_v2.requests.post",
                        side_effect=[_resp({"accessToken": "Bearer OLD"}), _resp({"accessToken": "Bearer NEW"})]),              mock.patch("ticket.fonepay_v2.requests.request",
                        side_effect=[_resp({}, 401), _resp({"paymentStatus": "pending"})]) as req:
            self.assertEqual(fonepay_v2.payment_status("ABC")["paymentStatus"], "pending")
        self.assertEqual(req.call_args.kwargs["headers"]["Authorization"], "Bearer NEW")

    def test_bank_list_failure_falls_back_to_qr(self):
        order = self._order()
        with mock.patch("ticket.fonepay_v2.requests.post", return_value=_resp({"accessToken": "Bearer T"})),              mock.patch("ticket.fonepay_v2.requests.request", side_effect=[_resp({"qrMessage": "Q2"}), _resp({}, 500)]):
            r = self.client.get(reverse("order_pay_fonepay", args=[order.public_id]))
        self.assertContains(r, "Q2")
        self.assertEqual(r.context["banks"], [])


@override_settings(**TEST_SETTINGS)
class PricePhaseTests(Base):
    FMT = "%Y-%m-%dT%H:%M"

    def _phases(self, *rows):
        from .models import PhasePrice, PricePhase
        for name, starts, vip, gold in rows:
            ph = PricePhase.objects.create(event=self.event, name=name, starts_at=starts)
            PhasePrice.objects.create(phase=ph, ticket_type=self.vip, price=Decimal(vip))
            PhasePrice.objects.create(phase=ph, ticket_type=self.gold, price=Decimal(gold))

    def fresh(self, tt):
        return TicketType.objects.get(pk=tt.pk)

    def test_active_phase_sets_price(self):
        now = timezone.now()
        self.vip.price = Decimal("2500"); self.vip.save()
        self._phases(("Early Bird", now - timedelta(days=3), "1000", "500"),
                     ("Phase 1", now - timedelta(hours=1), "1500", "700"),
                     ("Door Sale", now + timedelta(days=9), "2500", "1000"))
        vip = self.fresh(self.vip)
        self.assertEqual(vip.current_price, Decimal("1500"))
        self.assertEqual(vip.compare_price, Decimal("2500"))
        self.assertEqual(self.fresh(self.gold).current_price, Decimal("700"))
        ev = Event.objects.get(pk=self.event.pk)
        self.assertEqual(ev.current_phase.name, "Phase 1")
        self.assertEqual(ev.next_phase.name, "Door Sale")
        page = self.client.get(self.event.get_absolute_url())
        self.assertContains(page, "Phase 1 Tickets Are Available")
        self.assertContains(page, "Price changes on")

    def test_before_first_phase_uses_first_price(self):
        now = timezone.now()
        self._phases(("Early Bird", now + timedelta(days=1), "1000", "500"),
                     ("Door Sale", now + timedelta(days=9), "2500", "1000"))
        self.assertEqual(self.fresh(self.vip).current_price, Decimal("1000"))

    def test_no_phases_keeps_normal_price(self):
        self.assertEqual(self.fresh(self.vip).current_price, Decimal("5000"))
        self.assertIsNone(Event.objects.get(pk=self.event.pk).current_phase)

    def _organizer(self):
        org = Organizer.objects.create(user=self.user, company_name="Rockers", approved=True)
        self.event.organizer = org
        self.event.save()
        self.login()
        return org

    def _post(self, url, extra):
        start = timezone.localtime(timezone.now() + timedelta(days=20))
        data = {
            "name": "Rock Night", "category": self.cat.pk, "description": "x", "date": start.strftime(self.FMT),
            "location": "Kathmandu", "city": "Kathmandu",
            "tt-TOTAL_FORMS": "2", "tt-INITIAL_FORMS": "2", "tt-MIN_NUM_FORMS": "1", "tt-MAX_NUM_FORMS": "1000",
            "tt-0-id": self.vip.pk, "tt-0-name": "VIP", "tt-0-price": "", "tt-0-limit": "5", "tt-0-max_per_order": "10",
            "tt-0-active": "on",
            "tt-1-id": self.gold.pk, "tt-1-name": "Gold", "tt-1-price": "", "tt-1-limit": "100",
            "tt-1-max_per_order": "10", "tt-1-active": "on", "save": "1",
        }
        data.update(extra)
        return self.client.post(url, data), start

    def test_organizer_saves_phase_grid(self):
        self._organizer()
        now = timezone.localtime(timezone.now())
        grid = {"ph-TOTAL": "3"}
        rows = [("Early Bird", now - timedelta(days=1), "1000", "400"),
                ("Phase 1", now + timedelta(days=5), "1500", "600"),
                ("Door Sale", now + timedelta(days=19), "2000", "800")]
        for i, (name, starts, vip, gold) in enumerate(rows):
            grid.update({f"ph-{i}-name": name, f"ph-{i}-starts": starts.strftime(self.FMT),
                         f"ph-{i}-p-0": vip, f"ph-{i}-p-1": gold})
        url = reverse("organizer_event_edit", args=[self.event.pk])
        r, start = self._post(url, grid)
        self.assertEqual(r.status_code, 302, r.context and (r.context["formset"].errors, r.context["phase_errors"]))
        vip, gold = self.fresh(self.vip), self.fresh(self.gold)
        self.assertEqual(vip.price, Decimal("2000"))  # full price = last phase
        self.assertEqual(vip.current_price, Decimal("1000"))
        self.assertEqual(gold.current_price, Decimal("400"))
        self.assertEqual(timezone.localtime(vip.valid_from).strftime(self.FMT), start.strftime(self.FMT))
        self.assertEqual(self.event.price_phases.count(), 3)
        # edit page shows the saved rows again
        page = self.client.get(url)
        self.assertEqual([r["name"] for r in page.context["phase_rows"]], ["Early Bird", "Phase 1", "Door Sale"])
        # removing every phase clears them
        r, _ = self._post(url, {"ph-TOTAL": "0", "tt-0-price": "2000", "tt-1-price": "800"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.event.price_phases.count(), 0)

    def test_ticket_without_phase_prices_needs_its_own_price(self):
        # Gold has no price in any phase, so it is sold at the price on its own card - which is empty here
        self._organizer()
        now = timezone.localtime(timezone.now())
        r, _ = self._post(reverse("organizer_event_edit", args=[self.event.pk]), {
            "ph-TOTAL": "1", "ph-0-name": "Early Bird", "ph-0-starts": now.strftime(self.FMT), "ph-0-p-0": "900",
        })
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context["formset"].forms[1].errors.get("price"))
        self.assertEqual(self.event.price_phases.count(), 0)


# ---------------------------------------------------------------------------
# Offline QR tickets (super admin only)
# ---------------------------------------------------------------------------
class OfflineQRTests(Base):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser("boss", "boss@example.com", "pw-12345678!")
        org_user = User.objects.create_user("org@example.com", "org@example.com", "pw-12345678!")
        self.org = Organizer.objects.create(user=org_user, company_name="Rock Co", approved=True)
        Event.objects.filter(pk=self.event.pk).update(organizer=self.org)

    def generate(self, qty=5, value="", tt=None):
        self.client.force_login(self.admin)
        tt = tt or self.gold
        return self.client.post(reverse("offline_batches"), {
            "event": tt.event_id, "ticket_type": tt.pk, "quantity": qty, "unit_value": value, "note": "Printed for gate"})

    def scan(self, payload):
        return self.client.post(reverse("verify_ticket"), json.dumps({"qr_data": payload}),
                                content_type="application/json").json()

    def test_super_admin_generates_batch_that_uses_up_seats(self):
        before = TicketType.objects.get(pk=self.gold.pk).limit
        r = self.generate(qty=5)
        batch = OfflineBatch.objects.get()
        self.assertRedirects(r, reverse("offline_batches") + f"?ready={batch.pk}&fmt=pdf", fetch_redirect_response=False)
        tickets = Ticket.objects.filter(offline_batch=batch)
        self.assertEqual(tickets.count(), 5)
        self.assertEqual(set(tickets.values_list("payment_status", "source")), {("OFFLINE", "offline")})
        self.assertEqual(len(set(tickets.values_list("ticket_number", flat=True))), 5)  # unique numbers
        self.assertEqual(batch.unit_value, self.gold.price)                              # default = ticket price
        tt = TicketType.objects.get(pk=self.gold.pk)
        self.assertEqual(tt.limit, before - 5)
        self.assertEqual(tt.offline_issued, 5)
        self.assertEqual(tt.total_quantity, before)                                      # allocation unchanged
        self.assertEqual(batch.created_by, self.admin)

    def test_only_super_admin_can_generate(self):
        staff = User.objects.create_user("gate", password="pw", is_staff=True)
        for who in (self.org.user, staff, self.user):
            self.client.force_login(who)
            self.assertEqual(self.client.get(reverse("offline_batches")).status_code, 403)
            r = self.client.post(reverse("offline_batches"),
                                 {"event": self.event.pk, "ticket_type": self.gold.pk, "quantity": 3})
            self.assertEqual(r.status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("offline_batches")).status_code, 302)  # to login
        self.assertFalse(Ticket.objects.filter(source="offline").exists())

    def test_event_first_then_its_ticket_types(self):
        other = Event.objects.create(name="Jazz Eve", image="event_images/x.jpg", date=timezone.now() + timedelta(days=5),
                                     location="Lalitpur", category=self.cat, status=Event.STATUS_APPROVED)
        jazz = TicketType.objects.create(event=other, name="Floor", price=Decimal("800"), limit=50,
                                         valid_from=timezone.now(), valid_until=timezone.now() + timedelta(days=6))
        self.client.force_login(self.admin)
        r = self.client.get(reverse("offline_batches"))
        by_event = r.context["form"].ticket_types_by_event()
        self.assertEqual({t["id"] for t in by_event[str(self.event.pk)]}, {self.vip.pk, self.gold.pk})
        self.assertEqual([t["id"] for t in by_event[str(other.pk)]], [jazz.pk])
        self.assertContains(r, 'id="tt-data"')
        # a ticket type from another event is rejected, nothing is generated
        r = self.client.post(reverse("offline_batches"),
                             {"event": self.event.pk, "ticket_type": jazz.pk, "quantity": 2})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "belongs to a different event")
        self.assertFalse(OfflineBatch.objects.exists())

    def test_only_active_events_offered(self):
        now = timezone.now()
        past = Event.objects.create(name="Old Gig", image="event_images/x.jpg", date=now - timedelta(days=3),
                                    location="Kathmandu", category=self.cat, status=Event.STATUS_APPROVED)
        hidden = Event.objects.create(name="Draft Gig", image="event_images/x.jpg", date=now + timedelta(days=3),
                                      location="Kathmandu", category=self.cat, status=Event.STATUS_PENDING)
        running = Event.objects.create(name="Fest", image="event_images/x.jpg", date=now - timedelta(days=1),
                                       end_date=now + timedelta(days=1), location="Pokhara", category=self.cat,
                                       status=Event.STATUS_APPROVED)
        for e in (past, hidden, running):
            TicketType.objects.create(event=e, name="GA", price=Decimal("100"), limit=10,
                                      valid_from=now - timedelta(days=5), valid_until=now + timedelta(days=5))
        self.client.force_login(self.admin)
        offered = set(self.client.get(reverse("offline_batches")).context["form"].fields["event"].queryset)
        self.assertEqual(offered, {self.event, running})      # upcoming + still-running multi-day event
        # a hand-made request for a past event is refused and creates nothing
        tt = past.ticket_types.get()
        r = self.client.post(reverse("offline_batches"), {"event": past.pk, "ticket_type": tt.pk, "quantity": 2})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(OfflineBatch.objects.exists())

    def test_cannot_generate_more_than_seats_left(self):
        self.generate(qty=6, tt=self.vip)  # VIP has 5 seats
        self.assertFalse(OfflineBatch.objects.exists())
        self.assertEqual(TicketType.objects.get(pk=self.vip.pk).limit, 5)

    def test_scanner_accepts_offline_qr_once(self):
        self.generate(qty=1)
        t = Ticket.objects.get(source="offline")
        self.client.force_login(User.objects.create_user("gate", password="pw", is_staff=True))
        d = self.scan(t.qr_payload)
        self.assertEqual(d["status"], "valid")
        self.assertTrue(d["offline"])
        self.assertIn("OFFLINE", d["type"])
        self.assertEqual(self.scan(t.qr_payload)["status"], "used")
        # manual entry by printed ticket number works too (already used now)
        self.assertEqual(self.scan(t.ticket_number)["status"], "used")

    def test_revenue_kept_separate(self):
        self.make_paid_order(qty=2)                     # online: 2 x 3000
        self.generate(qty=4, value="500")               # offline: 4 x 500
        self.client.force_login(self.admin)
        r = self.client.get(reverse("panel_dashboard"))
        self.assertEqual(r.context["stats"]["month_revenue"], Decimal("6000"))  # online only
        self.assertEqual(r.context["offline"]["value"], Decimal("2000"))
        self.assertEqual(r.context["offline"]["n"], 4)
        self.client.force_login(self.org.user)
        r = self.client.get(reverse("organizer_reports"))
        self.assertEqual(r.context["totals"]["gross"], Decimal("6000"))         # online sales + payout
        self.assertEqual(r.context["totals"]["tickets"], 2)
        self.assertEqual(r.context["offline_totals"], {"n": 4, "scanned": 0, "value": Decimal("2000")})
        r = self.client.get(reverse("organizer_attendees", args=[self.event.pk]))
        self.assertEqual(r.context["tickets"].count(), 6)                         # 2 online + 4 offline
        self.assertContains(r, "Offline QR")
        self.assertEqual(self.client.get(reverse("offline_batches")).status_code, 403)  # still can't generate

    def test_void_cancels_unused_and_returns_seats(self):
        self.generate(qty=3)
        batch = OfflineBatch.objects.get()
        used, *unused = Ticket.objects.filter(offline_batch=batch).order_by("ticket_number")
        self.client.force_login(User.objects.create_user("gate", password="pw", is_staff=True))
        self.assertEqual(self.scan(used.qr_payload)["status"], "valid")
        limit_before = TicketType.objects.get(pk=self.gold.pk).limit
        self.client.force_login(self.admin)
        self.client.post(reverse("offline_void", args=[batch.pk]))
        used.refresh_from_db()
        self.assertEqual(used.status, "USED")                                     # scanned ticket kept
        self.assertEqual(Ticket.objects.filter(offline_batch=batch, status="CANCELLED").count(), 2)
        tt = TicketType.objects.get(pk=self.gold.pk)
        self.assertEqual(tt.limit, limit_before + 2)
        self.assertEqual(tt.offline_issued, 1)
        self.assertEqual(self.scan(unused[0].qr_payload)["status"], "invalid")    # voided code refused
        self.client.post(reverse("offline_void", args=[batch.pk]))                # voiding twice is harmless
        self.assertEqual(TicketType.objects.get(pk=self.gold.pk).limit, limit_before + 2)

    def test_print_sheet_pdf(self):
        self.generate(qty=13)  # 2 pages (12 per page)
        batch = OfflineBatch.objects.get()
        r = self.client.get(reverse("offline_sheet", args=[batch.pk]))
        self.assertEqual(r["Content-Type"], "application/pdf")
        self.assertTrue(r.content.startswith(b"%PDF"))
        self.client.force_login(self.org.user)
        self.assertEqual(self.client.get(reverse("offline_sheet", args=[batch.pk])).status_code, 403)

    def test_offline_breakdown_per_event_for_admin_and_organizer(self):
        now = timezone.now()
        other_org = Organizer.objects.create(
            user=User.objects.create_user("o2@example.com", "o2@example.com", "pw-12345678!"),
            company_name="Jazz Co", approved=True)
        jazz = Event.objects.create(name="Jazz Eve", image="event_images/x.jpg", date=now + timedelta(days=5),
                                    status=Event.STATUS_APPROVED, organizer=other_org)
        jazz_tt = TicketType.objects.create(event=jazz, name="Entry", price=Decimal("1000"), limit=50,
                                            valid_from=now - timedelta(hours=1), valid_until=now + timedelta(days=6))
        self.generate(qty=3)                       # Rock Night / Gold 3 x 3000
        self.generate(qty=2, value="0", tt=self.vip)  # Rock Night / VIP complimentary
        self.generate(qty=4, tt=jazz_tt)           # Jazz Eve (other organizer) 4 x 1000
        rock_batch = OfflineBatch.objects.get(ticket_type=self.gold)
        self.client.post(reverse("offline_void", args=[OfflineBatch.objects.get(ticket_type=jazz_tt).pk]))

        # Super admin: per event, per ticket type, voided codes excluded from value
        r = self.client.get(reverse("offline_batches"))
        events = {e["name"]: e for e in r.context["offline_events"]}
        self.assertEqual(events["Rock Night"]["active"], 5)
        self.assertEqual(events["Rock Night"]["value"], Decimal("9000"))
        self.assertEqual(events["Rock Night"]["batches"], 2)
        self.assertEqual({t["name"]: t["value"] for t in events["Rock Night"]["types"]},
                         {"Gold": Decimal("9000"), "VIP": Decimal("0")})
        self.assertEqual((events["Jazz Eve"]["voided"], events["Jazz Eve"]["value"]), (4, Decimal("0")))
        r = self.client.get(reverse("offline_batches"), {"event": jazz.pk})
        self.assertEqual([e["name"] for e in r.context["offline_events"]], ["Jazz Eve"])
        self.assertTrue(all(b.event_id == jazz.pk for b in r.context["batches"]))
        csv_text = self.client.get(reverse("offline_batches"), {"export": "csv"}).content.decode()
        self.assertIn("Rock Night", csv_text)
        self.assertIn("ALL EVENTS", csv_text)

        # Scanning updates the scanned value
        Ticket.objects.filter(offline_batch=rock_batch).update(status="USED")
        events = {e["name"]: e for e in self.client.get(reverse("offline_batches")).context["offline_events"]}
        self.assertEqual(events["Rock Night"]["scanned_value"], Decimal("9000"))

        # Organizer: only their own events, read-only page + dashboard + CSV
        self.client.force_login(self.org.user)
        r = self.client.get(reverse("organizer_offline"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual([e["name"] for e in r.context["offline_events"]], ["Rock Night"])
        self.assertEqual({b.event_id for b in r.context["batches"]}, {self.event.pk})
        self.assertNotContains(r, "Jazz Eve")
        self.assertNotContains(r, reverse("offline_tickets", args=[rock_batch.pk]))  # no downloads for organizers
        self.assertContains(self.client.get(reverse("organizer_dashboard")), reverse("organizer_offline"))
        csv_text = self.client.get(reverse("organizer_offline"), {"export": "csv"}).content.decode()
        self.assertIn("Rock Night", csv_text)
        self.assertNotIn("Jazz Eve", csv_text)

    def test_complete_event_settlement_and_expired_offline(self):
        from .models import Notification, RefundRequest
        order, tickets = self.make_paid_order(qty=2)        # online: 2 x Gold 3000
        self.generate(qty=3)                                # offline: 3 x Gold 3000
        Ticket.objects.filter(pk=tickets[0].pk).update(status="USED")
        offline = list(Ticket.objects.filter(source=Ticket.SOURCE_OFFLINE).order_by("ticket_number"))
        Ticket.objects.filter(pk=offline[0].pk).update(status="USED")
        url = reverse("event_settlement", args=[self.event.pk])

        # Not over yet: live numbers, cannot complete
        self.client.post(url, {"action": "complete"})
        self.event.refresh_from_db()
        self.assertFalse(self.event.is_completed)

        past = timezone.now() - timedelta(days=1)
        Event.objects.filter(pk=self.event.pk).update(date=past, end_date=None)
        s = self.client.get(url).context["s"]
        self.assertEqual((s["online"]["tickets"], s["online"]["checked_in"], s["online"]["no_show"]), (2, 1, 1))
        self.assertEqual(Decimal(s["online"]["gross"]), Decimal("6000"))
        self.assertEqual((s["offline"]["active"], s["offline"]["scanned"], s["offline"]["expired"]), (3, 1, 2))
        self.assertEqual(Decimal(s["offline"]["expired_value"]), Decimal("6000"))
        self.assertEqual((s["attendance"]["valid"], s["attendance"]["admitted"]), (5, 2))
        gold = next(t for t in s["types"] if t["name"] == "Gold")
        self.assertEqual((gold["online"]["tickets"], gold["offline"]["expired"]), (2, 2))

        # Offline report: event ended, unused codes shown as expired
        r = self.client.get(reverse("offline_batches"))
        ev = r.context["offline_events"][0]
        self.assertTrue(ev["ended"])
        self.assertEqual(r.context["offline_totals"]["expired"], 2)
        self.assertContains(r, "2 expired")

        # Complete: frozen snapshot, payout reference, organizer notified
        self.client.post(url, {"action": "complete", "payout_reference": "NIBL-778", "note": "Paid"})
        self.event.refresh_from_db()
        self.assertTrue(self.event.is_completed)
        self.assertEqual(self.event.payout_reference, "NIBL-778")
        self.assertTrue(Notification.objects.filter(user=self.org.user, title__contains="Settlement").exists())
        Ticket.objects.filter(pk=tickets[1].pk).update(status="USED")    # later change...
        s = self.client.get(url).context["s"]
        self.assertEqual(s["online"]["checked_in"], 1)                    # ...does not touch the locked numbers

        # Locked: no voiding, no refund approval
        batch = OfflineBatch.objects.get()
        self.client.post(reverse("offline_void", args=[batch.pk]))
        self.assertFalse(Ticket.objects.filter(offline_batch=batch, status="CANCELLED").exists())
        refund = RefundRequest.objects.create(order=order, user=self.user, reason="late")
        self.client.post(reverse("panel_action", args=["refund", refund.pk, "approve"]))
        refund.refresh_from_db()
        self.assertEqual(refund.status, RefundRequest.STATUS_PENDING)

        # Organizer: read-only settlement page, editing blocked
        self.client.force_login(self.org.user)
        r = self.client.get(reverse("organizer_settlement", args=[self.event.pk]))
        self.assertContains(r, "NIBL-778")
        self.assertNotContains(r, "MeroTicket income")
        self.assertRedirects(self.client.get(reverse("organizer_event_edit", args=[self.event.pk])),
                             reverse("organizer_settlement", args=[self.event.pk]), fetch_redirect_response=False)
        self.assertEqual(self.client.post(url, {"action": "reopen"}).status_code, 403)   # super admin only

        # Reopen: live again
        self.client.force_login(self.admin)
        self.client.post(url, {"action": "reopen"})
        self.event.refresh_from_db()
        self.assertFalse(self.event.is_completed)
        self.assertEqual(self.client.get(url).context["s"]["online"]["checked_in"], 2)

    def test_event_report_and_file_cleanup(self):
        self._report_and_cleanup()

    def _report_and_cleanup(self):
        from django.core.files.storage import default_storage
        exists = default_storage.exists
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.core.management import call_command
        from PIL import Image
        from .models import Review, TicketDesign
        from .services import DESIGN_PX
        order, tickets = self.make_paid_order(qty=2)          # stores a QR image + receipt per ticket
        buf = BytesIO()
        Image.new("RGB", DESIGN_PX, "orange").save(buf, format="PNG")
        self.client.force_login(self.admin)
        self.client.post(reverse("offline_batches"), {
            "event": self.event.pk, "ticket_type": self.gold.pk, "quantity": 3, "unit_value": "", "note": "",
            "design_image": SimpleUploadedFile("d.png", buf.getvalue(), content_type="image/png")})
        self.assertEqual(self.scan(tickets[0].qr_payload)["status"], "valid")    # admitted
        self.assertEqual(self.scan(tickets[0].qr_payload)["status"], "used")     # repeat at the gate
        Review.objects.create(event=self.event, user=self.user, rating=4)

        # End-of-event report (super admin and the event's organizer)
        r = self.client.get(reverse("event_report", args=[self.event.pk])).context["r"]
        self.assertEqual(sum(r["timeline"]["counts"]), 1)
        self.assertEqual((r["gate_totals"]["valid"], r["gate_totals"]["repeat"]), (1, 1))
        gold = next(t for t in r["types"] if t["name"] == "Gold")
        self.assertEqual((gold["online"], gold["offline"], gold["admitted"], gold["no_show"]), (2, 3, 1, 4))
        self.assertEqual(sum(r["sales"]["online"]), 2)
        self.assertEqual(sum(r["sales"]["offline"]), 3)
        self.assertEqual(r["methods"][0]["tickets"], 2)
        self.assertEqual(r["reviews"]["avg"], 4)
        self.client.force_login(self.org.user)
        self.assertEqual(self.client.get(reverse("organizer_event_report", args=[self.event.pk])).status_code, 200)
        other = User.objects.create_user("o3@example.com", "o3@example.com", "pw-12345678!")
        Organizer.objects.create(user=other, company_name="Other", approved=True)
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse("organizer_event_report", args=[self.event.pk])).status_code, 404)

        # Cleanup: only after completion; files go, numbers and downloads stay
        self.client.force_login(self.admin)
        url = reverse("event_settlement", args=[self.event.pk])
        paths = [t.qr_image.name for t in Ticket.objects.filter(order=order)] + [TicketDesign.objects.get().image.name]
        self.assertTrue(all(exists(p) for p in paths))
        self.client.post(url, {"action": "cleanup"})                      # not completed: refused
        self.assertTrue(all(exists(p) for p in paths))
        Event.objects.filter(pk=self.event.pk).update(date=timezone.now() - timedelta(days=200), end_date=None)
        self.client.post(url, {"action": "complete"})
        self.assertEqual(self.client.get(url).context["files"]["files"], 5)  # 2 QR + 2 receipts + 1 design
        Event.objects.filter(pk=self.event.pk).update(completed_at=timezone.now() - timedelta(days=100))
        call_command("cleanup_event_files", "--days", "90", "--dry-run", stdout=StringIO())
        self.assertTrue(all(exists(p) for p in paths))                # dry run deletes nothing
        call_command("cleanup_event_files", "--days", "90", stdout=StringIO())
        self.assertFalse(any(exists(p) for p in paths))
        self.event.refresh_from_db()
        self.assertIsNotNone(self.event.files_cleaned_at)
        self.assertFalse(TicketDesign.objects.exists())
        self.assertIsNone(OfflineBatch.objects.get().design)
        self.assertFalse(Ticket.objects.filter(order=order).exclude(qr_image="").exists())
        self.assertEqual(Decimal(self.event.settlement["online"]["gross"]), Decimal("6000"))  # numbers kept
        self.assertEqual(self.client.get(reverse("order_pdf", args=[order.public_id]))["Content-Type"],
                         "application/pdf")                                   # customer download still works
        self.assertContains(self.client.get(url), "Stored files were deleted")

    def test_generate_with_design_and_download(self):
        import tempfile
        from django.test import override_settings
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            self._design_flow()

    def _design_flow(self):
        import zipfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image
        from .models import TicketDesign
        from .services import DESIGN_PX

        def image(size):
            buf = BytesIO()
            Image.new("RGB", size, "orange").save(buf, format="PNG")
            return SimpleUploadedFile("design.png", buf.getvalue(), content_type="image/png")

        def post(qty, output="pdf", **extra):
            self.client.force_login(self.admin)
            data = {"event": self.gold.event_id, "ticket_type": self.gold.pk, "quantity": qty, "unit_value": "",
                    "note": "", "output": output}
            data.update(extra)
            return self.client.post(reverse("offline_batches"), data)

        # Wrong-shaped design: form error, nothing generated
        r = post(5, design_image=image((1000, 1000)))
        self.assertEqual(r.status_code, 200)
        self.assertFalse(OfflineBatch.objects.exists())

        # event -> type -> qty -> price -> design upload -> PNG: generated, then redirected to the download
        r = post(5, output="png", design_image=image(DESIGN_PX))
        batch = OfflineBatch.objects.get()
        design = TicketDesign.objects.get()
        self.assertEqual(batch.design, design)
        self.assertEqual(design.created_by, self.admin)
        self.assertRedirects(r, reverse("offline_batches") + f"?ready={batch.pk}&fmt=png", fetch_redirect_response=False)
        page = self.client.get(r["Location"])
        url = page.context["ready"]["url"]
        self.assertIn(f"design={design.pk}", url)

        r = self.client.get(url)
        self.assertEqual(r["Content-Type"], "application/zip")
        names = zipfile.ZipFile(BytesIO(b"".join(r.streaming_content))).namelist()
        self.assertEqual(len(names), 5)
        self.assertTrue(all(n.endswith(".png") for n in names))

        dl = reverse("offline_tickets", args=[batch.pk])
        for params, ctype in (({"fmt": "pdf", "design": design.pk}, "application/pdf"),  # designed PDF
                              ({"fmt": "pdf", "design": ""}, "application/pdf"),         # QR only PDF
                              ({"fmt": "png", "design": ""}, "application/zip")):        # QR only PNGs
            self.assertEqual(self.client.get(dl, params)["Content-Type"], ctype)
        self.assertEqual(self.client.get(dl, {"fmt": "exe"}).status_code, 404)

        # Reuse the saved design for the next batch
        post(2, saved_design=design.pk)
        self.assertEqual(OfflineBatch.objects.order_by("-pk").first().design, design)

        for fmt, ctype in (("pdf", "application/pdf"), ("png", "image/png")):
            self.assertEqual(self.client.get(reverse("offline_design_template", args=[fmt]))["Content-Type"], ctype)

        self.client.force_login(self.org.user)  # super admin only
        self.assertEqual(self.client.get(dl, {"fmt": "pdf", "design": design.pk}).status_code, 403)
        self.client.force_login(self.admin)
        self.client.post(reverse("offline_design_delete", args=[design.pk]))
        self.assertFalse(TicketDesign.objects.exists())
        batch.refresh_from_db()
        self.assertIsNone(batch.design)  # batch kept, falls back to QR only


# ---------------------------------------------------------------------------
# Gate staff: scanner-only logins created by an organizer
# ---------------------------------------------------------------------------
class GateStaffTests(Base):
    PW = "Gate-pass-2026!"

    def setUp(self):
        super().setUp()
        now = timezone.now()
        self.org = Organizer.objects.create(
            user=User.objects.create_user("org@example.com", "org@example.com", "pw-12345678!"),
            company_name="Rock Co", approved=True)
        Event.objects.filter(pk=self.event.pk).update(organizer=self.org)
        self.event2 = Event.objects.create(name="Rock Night 2", image="event_images/x.jpg", date=now + timedelta(days=20),
                                           location="Pokhara", category=self.cat, status=Event.STATUS_APPROVED,
                                           organizer=self.org)
        self.other_org = Organizer.objects.create(
            user=User.objects.create_user("other@example.com", "other@example.com", "pw-12345678!"),
            company_name="Jazz Co", approved=True)
        self.other_event = Event.objects.create(name="Jazz Eve", image="event_images/x.jpg", date=now + timedelta(days=5),
                                                location="Lalitpur", category=self.cat, status=Event.STATUS_APPROVED,
                                                organizer=self.other_org)
        self.jazz = TicketType.objects.create(event=self.other_event, name="Floor", price=Decimal("800"), limit=50,
                                              valid_from=now - timedelta(hours=1), valid_until=now + timedelta(days=6))

    def create_login(self, username="rock-gate1", events=(), types=(), name="Gate One"):
        self.client.force_login(self.org.user)
        r = self.client.post(reverse("organizer_gate_staff"), {
            "full_name": name, "username": username, "password1": self.PW, "password2": self.PW,
            "events": [e.pk for e in events], "ticket_types": [t.pk for t in types]})
        self.client.logout()
        return r

    def ticket(self, tt):
        order = create_order(lines=[(tt, 1, tt.price)], name="A", phone="9800000000", email="a@x.com")
        return finalize_order(order.pk, f"TX-{tt.pk}-{order.pk}", {}, payment_method="khalti")[1][0]

    def login_as_gate(self, username="rock-gate1", pw=None):
        return self.client.post(reverse("login"), {"username": username, "password": pw or self.PW})

    def scan(self, t):
        return self.client.post(reverse("verify_ticket"), json.dumps({"qr_data": t.qr_payload}),
                                content_type="application/json").json()

    def test_organizer_creates_scanner_only_login(self):
        r = self.create_login()
        self.assertRedirects(r, reverse("organizer_gate_staff"), fetch_redirect_response=False)
        gs = GateStaff.objects.get()
        self.assertEqual(gs.organizer, self.org)
        self.assertFalse(gs.user.is_staff)       # NOT Django staff: no admin dashboard access
        self.assertFalse(gs.user.is_superuser)
        r = self.login_as_gate()                  # logs in with the username
        self.assertRedirects(self.client.get(r.url), reverse("scanner_page"), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("scanner_page")).status_code, 200)

    def test_duplicate_username_rejected(self):
        self.create_login()
        self.create_login()
        self.assertEqual(GateStaff.objects.count(), 1)
        self.client.force_login(self.org.user)
        r = self.client.post(reverse("organizer_gate_staff"), {"full_name": "X", "username": "ram@example.com",
                                                               "password1": self.PW, "password2": self.PW})
        self.assertContains(r, "already taken")   # clashes with an existing user's username/email

    def test_scans_only_own_organizers_tickets(self):
        self.create_login()
        mine, theirs = self.ticket(self.gold), self.ticket(self.jazz)
        self.login_as_gate()
        self.assertEqual(self.scan(mine)["status"], "valid")
        d = self.scan(theirs)
        self.assertEqual(d["status"], "invalid")
        self.assertIn("another organizer", d["message"])
        theirs.refresh_from_db()
        self.assertEqual(theirs.status, "VALID")  # untouched

    def test_assigned_events_only(self):
        tt2 = TicketType.objects.create(event=self.event2, name="GA", price=Decimal("500"), limit=50,
                                        valid_from=timezone.now() - timedelta(hours=1),
                                        valid_until=timezone.now() + timedelta(days=30))
        self.create_login(events=[self.event2])
        self.login_as_gate()
        d = self.scan(self.ticket(self.gold))     # event 1: not assigned
        self.assertEqual(d["status"], "invalid")
        self.assertIn("not assigned", d["message"])
        self.assertEqual(self.scan(self.ticket(tt2))["status"], "valid")

    def test_gate_staff_cannot_open_other_areas(self):
        self.create_login()
        self.login_as_gate()
        self.assertEqual(self.client.get(reverse("panel_dashboard")).status_code, 302)      # to admin login
        self.assertEqual(self.client.get("/admin/").status_code, 302)
        self.assertEqual(self.client.get(reverse("offline_batches")).status_code, 403)
        self.assertRedirects(self.client.get(reverse("organizer_dashboard")), reverse("organizer_apply"),
                             fetch_redirect_response=False)
        self.assertRedirects(self.client.get(reverse("organizer_apply")), reverse("scanner_page"),
                             fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("organizer_gate_staff")).status_code, 302)
        r = self.client.get(reverse("scanner_page"))
        self.assertContains(r, reverse("scanner_log"))
        self.assertNotContains(r, reverse("profile"))   # limited account menu

    def test_scan_log_for_scanner_and_organizer(self):
        self.create_login()
        t = self.ticket(self.gold)
        self.login_as_gate()
        self.scan(t)
        self.scan(t)                               # second time: already used
        r = self.client.get(reverse("scanner_log"))
        self.assertEqual(r.context["stats"]["today_admitted"], 1)
        self.assertEqual(r.context["stats"]["today_total"], 2)
        self.assertContains(r, t.display_number)
        self.assertContains(r, "Already used")
        gs = GateStaff.objects.get()
        self.client.force_login(self.org.user)     # the organizer sees this scanner's log
        r = self.client.get(reverse("organizer_gate_staff_detail", args=[gs.pk]))
        self.assertEqual(r.context["stats"]["all_admitted"], 1)
        r = self.client.get(reverse("organizer_gate_staff"))
        self.assertEqual(r.context["staff"][0].today_admitted, 1)
        self.client.force_login(self.other_org.user)  # another organizer cannot see it
        self.assertEqual(self.client.get(reverse("organizer_gate_staff_detail", args=[gs.pk])).status_code, 404)

    def test_deactivate_and_reset_password(self):
        self.create_login()
        gs = GateStaff.objects.get()
        gate = Client()
        gate.post(reverse("login"), {"username": "rock-gate1", "password": self.PW})
        self.assertEqual(gate.get(reverse("scanner_page")).status_code, 200)
        self.client.force_login(self.org.user)
        new_pw = "Brand-new-gate-77"
        self.client.post(reverse("organizer_gate_staff_detail", args=[gs.pk]),
                         {"action": "password", "password1": new_pw, "password2": new_pw})
        self.assertEqual(gate.get(reverse("scanner_page")).status_code, 302)   # signed out everywhere
        self.assertFalse(Client().login(username="rock-gate1", password=self.PW))
        self.assertTrue(Client().login(username="rock-gate1", password=new_pw))
        self.client.post(reverse("organizer_gate_staff_detail", args=[gs.pk]),
                         {"action": "update", "full_name": "Gate One"})          # "active" unticked
        gs.refresh_from_db()
        self.assertFalse(gs.active)
        self.assertFalse(Client().login(username="rock-gate1", password=new_pw))  # cannot log in any more

    # --- Gate rules + ticket-type badge -------------------------------------------------------
    def test_scan_result_has_type_and_colour(self):
        self.create_login()
        self.login_as_gate()
        d = self.scan(self.ticket(self.vip))
        self.assertEqual((d["status"], d["type_name"], d["color"]), ("valid", "VIP", "gold"))
        TicketType.objects.filter(pk=self.gold.pk).update(badge_color="red")   # organizer's own choice wins
        self.assertEqual(self.scan(self.ticket(self.gold))["color"], "red")

    def test_auto_colours(self):
        self.assertEqual(TicketType(name="General Admission").scanner_color, "blue")
        self.assertEqual(TicketType(name="VVIP Lounge").scanner_color, "gold")
        self.assertIn(TicketType(name="Student").scanner_color, TicketType._AUTO_COLORS)

    def test_vip_gate_refuses_other_types_without_using_the_ticket(self):
        self.create_login(types=[self.vip], name="VIP Gate")
        self.create_login(username="rock-gate2", name="Main Gate")       # no rules: admits everything
        gold = self.ticket(self.gold)
        self.login_as_gate()
        d = self.scan(gold)
        self.assertEqual(d["status"], "wrong_gate")
        self.assertIn("Gold ticket", d["message"])
        self.assertIn("Main Gate", d["note"])                             # where to send them
        gold.refresh_from_db()
        self.assertEqual(gold.status, "VALID")                           # still usable at the right gate
        self.assertEqual(self.scan(self.ticket(self.vip))["status"], "valid")
        self.assertEqual(ScanLog.objects.filter(result="wrong_gate").count(), 1)
        self.client.logout()
        self.login_as_gate("rock-gate2")
        self.assertEqual(self.scan(gold)["status"], "valid")

    def test_gate_rule_only_restricts_events_with_ticked_types(self):
        tt2 = TicketType.objects.create(event=self.event2, name="GA", price=Decimal("500"), limit=50,
                                        valid_from=timezone.now() - timedelta(hours=1),
                                        valid_until=timezone.now() + timedelta(days=30))
        self.create_login(types=[self.vip])        # rule set for event 1 only
        self.login_as_gate()
        self.assertEqual(self.scan(self.ticket(tt2))["status"], "valid")

    def test_organizer_scans_ignore_gate_rules(self):
        self.client.force_login(self.org.user)
        self.assertEqual(self.scan(self.ticket(self.gold))["status"], "valid")

    def test_gate_rules_form(self):
        self.create_login(events=[self.event2], types=[self.vip])        # VIP is not an event-2 type
        self.assertEqual(GateStaff.objects.count(), 0)
        self.create_login(types=[self.vip, self.gold])
        gs = GateStaff.objects.get()
        self.assertEqual(set(gs.ticket_types.all()), {self.vip, self.gold})
        self.client.force_login(self.org.user)
        r = self.client.get(reverse("organizer_gate_staff_detail", args=[gs.pk]))
        self.assertContains(r, "Ticket types they can admit")
        self.client.post(reverse("organizer_gate_staff_detail", args=[gs.pk]),
                         {"action": "update", "full_name": "Gate One", "active": "on", "ticket_types": [self.vip.pk]})
        self.assertEqual(list(gs.ticket_types.all()), [self.vip])
        self.assertContains(self.client.get(reverse("organizer_gate_staff")), "Only: VIP")


# ---------------------------------------------------------------------------
# Organizer: delete events without orders, hide events with sales
# ---------------------------------------------------------------------------
class OrganizerEventDeleteTests(Base):
    def setUp(self):
        super().setUp()
        self.org = Organizer.objects.create(
            user=User.objects.create_user("org@example.com", "org@example.com", "pw-12345678!"),
            company_name="Rock Co", approved=True)
        Event.objects.filter(pk=self.event.pk).update(organizer=self.org)
        self.client.force_login(self.org.user)

    def delete(self, name, event=None):
        return self.client.post(reverse("organizer_event_delete", args=[(event or self.event).pk]), {"confirm_name": name})

    def test_event_without_orders_can_be_deleted_after_typing_its_name(self):
        r = self.client.get(reverse("organizer_events"))
        self.assertContains(r, reverse("organizer_event_delete", args=[self.event.pk]))
        r = self.delete("Wrong name")
        self.assertContains(r, "does not match")
        self.assertTrue(Event.objects.filter(pk=self.event.pk).exists())
        r = self.delete("  rock   night ")                    # case / spaces do not matter
        self.assertRedirects(r, reverse("organizer_events"), fetch_redirect_response=False)
        self.assertFalse(Event.objects.filter(pk=self.event.pk).exists())
        self.assertFalse(TicketType.objects.filter(pk__in=[self.vip.pk, self.gold.pk]).exists())

    def test_abandoned_unpaid_order_blocks_delete(self):
        create_order(lines=[(self.gold, 1, self.gold.price)], name="A", phone="9800000000", email="a@x.com")
        r = self.client.get(reverse("organizer_events"))
        self.assertNotContains(r, reverse("organizer_event_delete", args=[self.event.pk]))
        self.assertContains(r, reverse("organizer_event_cancel", args=[self.event.pk]))
        r = self.client.get(reverse("organizer_event_delete", args=[self.event.pk]))
        self.assertContains(r, "cannot be deleted")
        self.assertContains(r, "Hide from website")
        self.delete("Rock Night")                                  # a direct POST is refused too
        self.assertTrue(Event.objects.filter(pk=self.event.pk).exists())

    def test_paid_tickets_block_delete(self):
        self.make_paid_order(qty=1)
        self.delete("Rock Night")
        self.assertTrue(Event.objects.filter(pk=self.event.pk).exists())
        self.assertEqual(Ticket.objects.filter(ticket_type__event=self.event).count(), 1)

    def test_order_arriving_meanwhile_is_caught(self):
        from .services import OrderError, delete_event
        create_order(lines=[(self.gold, 1, self.gold.price)], name="A", phone="9800000000", email="a@x.com")
        with self.assertRaises(OrderError):
            delete_event(self.event)
        self.assertTrue(Event.objects.filter(pk=self.event.pk).exists())

    def test_cannot_delete_or_hide_another_organizers_event(self):
        other = Organizer.objects.create(
            user=User.objects.create_user("o2@example.com", "o2@example.com", "pw-12345678!"),
            company_name="Jazz Co", approved=True)
        self.client.force_login(other.user)
        self.assertEqual(self.delete("Rock Night").status_code, 404)
        self.assertEqual(self.client.post(reverse("organizer_event_visibility", args=[self.event.pk])).status_code, 404)
        self.assertTrue(Event.objects.get(pk=self.event.pk).active)

    def test_hide_and_show_event_with_sales(self):
        order, tickets = self.make_paid_order(qty=1)
        self.client.post(reverse("organizer_event_visibility", args=[self.event.pk]))
        self.event.refresh_from_db()
        self.assertFalse(self.event.active)
        self.assertContains(self.client.get(reverse("organizer_events")), "Hidden")
        self.assertEqual(self.client.get(self.event.get_absolute_url()).status_code, 200)   # organizer preview
        anon = Client()
        self.assertEqual(anon.get(self.event.get_absolute_url()).status_code, 404)        # public: gone
        self.assertEqual(anon.get(order.get_absolute_url()).status_code, 200)              # buyers keep tickets
        self.client.post(reverse("organizer_event_visibility", args=[self.event.pk]))
        self.event.refresh_from_db()
        self.assertTrue(self.event.active)


# ---------------------------------------------------------------------------
# Inactivity logout (8 minutes)
# ---------------------------------------------------------------------------
class SessionTimeoutTests(Base):
    def test_settings(self):
        from django.conf import settings
        self.assertEqual(settings.SESSION_IDLE_MINUTES, 8)
        self.assertEqual(settings.SESSION_COOKIE_AGE, 8 * 60)
        self.assertTrue(settings.SESSION_SAVE_EVERY_REQUEST)   # every request resets the timer

    def test_password_login_lasts_8_minutes_and_no_remember_me(self):
        r = self.client.get(reverse("login"))
        self.assertNotContains(r, "remember_me")
        self.client.post(reverse("login"), {"username": "ram@example.com", "password": "S3cure-pass!"})
        self.assertEqual(self.client.session.get_expiry_age(), 8 * 60)

    def test_keepalive(self):
        self.assertEqual(self.client.get(reverse("session_keepalive")).json()["authenticated"], False)
        self.login()
        d = self.client.get(reverse("session_keepalive")).json()
        self.assertTrue(d["authenticated"])
        self.assertEqual(d["idle_seconds"], 480)

    def test_page_carries_idle_settings_for_logged_in_users_only(self):
        self.assertNotContains(self.client.get(reverse("home")), "data-idle-seconds")
        self.login()
        r = self.client.get(reverse("home"))
        self.assertContains(r, 'data-idle-seconds="480"')
        self.assertContains(r, reverse("session_keepalive"))

    def test_timeout_logout_returns_to_page_after_login(self):
        self.login()
        r = self.client.get(reverse("logout") + "?timeout=1&next=/account/bookings/")
        self.assertRedirects(r, reverse("login") + "?next=/account/bookings/", fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)
        r = self.client.get(r.url)
        self.assertContains(r, "logged out after 8 minutes of inactivity")
        # an outside "next" is ignored
        self.login()
        r = self.client.get(reverse("logout") + "?timeout=1&next=https://evil.example/")
        self.assertEqual(r.url, reverse("login"))

    def test_old_remember_me_logins_get_the_8_minute_limit(self):
        self.login()
        s = self.client.session
        s.set_expiry(60 * 60 * 24 * 30)            # a 30-day "Remember me" login from before the change
        s.save()
        self.client.get(reverse("profile"))
        self.assertEqual(self.client.session.get_expiry_age(), 8 * 60)

    def test_expired_session_is_logged_out(self):
        from django.contrib.sessions.models import Session
        self.login()
        self.assertEqual(self.client.get(reverse("profile")).status_code, 200)
        key = self.client.session.session_key
        Session.objects.filter(session_key=key).update(expire_date=timezone.now() - timedelta(seconds=1))
        r = self.client.get(reverse("profile"))
        self.assertEqual(r.status_code, 302)                     # sent to login
        self.assertIn(reverse("login"), r.url)


# ---------------------------------------------------------------------------
# Commission per event, coupon funding, sales & income
# ---------------------------------------------------------------------------
@override_settings(DEFAULT_COMMISSION_PERCENT=5)  # the expected amounts below are worked out at 5%
class MoneyTests(Base):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser("boss", "boss@example.com", "pw-12345678!")
        ou = User.objects.create_user("org@example.com", "org@example.com", "pw-12345678!")
        self.org = Organizer.objects.create(user=ou, company_name="Rock Co", approved=True)
        Event.objects.filter(pk=self.event.pk).update(organizer=self.org)
        self.event.refresh_from_db()

    def buy(self, lines, coupon=None, user=None):
        from .services import price_lines
        priced = [(tt, q, tt.price) for tt, q in lines]
        _, discount, _, coupon = price_lines(priced, coupon)
        order = create_order(lines=priced, name="Ram", phone="9800000000", email="ram@example.com",
                             user=user or self.user, coupon=coupon)
        finalize_order(order.pk, f"TX-{order.pk}", {}, payment_method="khalti")
        return PaymentOrder.objects.get(pk=order.pk)

    def coupon(self, **kw):
        defaults = dict(code="SAVE10", discount_type="percent", discount_value=Decimal("10"))
        defaults.update(kw)
        return Coupon.objects.create(**defaults)

    def test_rate_falls_back_event_then_organizer_then_default(self):
        self.assertEqual(self.event.effective_commission, Decimal("5"))       # platform default
        self.org.commission_percent = Decimal("7")
        self.org.save()
        self.event.refresh_from_db()
        self.assertEqual(self.event.effective_commission, Decimal("7"))       # organizer's rate
        self.event.commission_percent = Decimal("12.5")
        self.assertEqual(self.event.effective_commission, Decimal("12.5"))    # event's own rate

    def test_commission_recorded_at_sale_and_kept_after_rate_change(self):
        Event.objects.filter(pk=self.event.pk).update(commission_percent=Decimal("10"))
        o1 = self.buy([(self.gold, 2)])
        Event.objects.filter(pk=self.event.pk).update(commission_percent=Decimal("20"))
        o2 = self.buy([(self.gold, 1)])
        self.assertEqual({t.commission_rate for t in o1.tickets.all()}, {Decimal("10")})
        self.assertEqual({t.commission_amount for t in o1.tickets.all()}, {Decimal("300")})   # 10% of 3000
        self.assertEqual(o2.tickets.get().commission_amount, Decimal("600"))                 # 20% of 3000

    def _split_check(self, order):
        ts = list(order.tickets.all())
        self.assertEqual(sum(t.discount_amount for t in ts), order.discount)                 # exact, no lost paisa
        self.assertEqual(sum(t.amount_paid for t in ts), order.total_amount)                  # = what the gateway got
        self.assertEqual(sum(t.platform_income + t.organizer_payout for t in ts), order.total_amount)
        return ts

    def test_platform_funded_coupon_does_not_reduce_organizer_payout(self):
        o = self.buy([(self.gold, 2)], coupon=self.coupon(funded_by="platform"))   # 6000 - 600
        ts = self._split_check(o)
        self.assertEqual(sum(t.organizer_payout for t in ts), Decimal("5700"))   # 6000 - 5% commission
        self.assertEqual(sum(t.platform_income for t in ts), Decimal("-300"))    # 300 commission - 600 promo

    def test_organizer_funded_coupon_comes_out_of_payout(self):
        o = self.buy([(self.gold, 2)], coupon=self.coupon(funded_by="organizer"))
        ts = self._split_check(o)
        self.assertEqual(sum(t.organizer_payout for t in ts), Decimal("5100"))   # 6000 - 300 - 600
        self.assertEqual(sum(t.platform_income for t in ts), Decimal("300"))

    def test_shared_coupon_splits_the_discount(self):
        o = self.buy([(self.gold, 2)], coupon=self.coupon(funded_by="shared", platform_share_percent=Decimal("25")))
        ts = self._split_check(o)
        self.assertEqual(sum(t.platform_discount for t in ts), Decimal("150"))   # 25% of 600
        self.assertEqual(sum(t.organizer_payout for t in ts), Decimal("5250"))   # 6000 - 300 - 450
        self.assertEqual(sum(t.platform_income for t in ts), Decimal("150"))     # 300 - 150

    def test_uneven_discount_spread_adds_up_exactly(self):
        c = self.coupon(discount_type="fixed", discount_value=Decimal("1000"))
        o = self.buy([(self.vip, 1), (self.gold, 2)], coupon=c)                  # 5000 + 3000 + 3000
        self._split_check(o)

    def test_sales_report_is_super_admin_only_and_totals_match(self):
        self.buy([(self.gold, 2)], coupon=self.coupon(funded_by="organizer"))
        self.buy([(self.vip, 1)])
        staff = User.objects.create_user("staffer", password="pw", is_staff=True)
        for who in (staff, self.org.user, self.user):
            self.client.force_login(who)
            self.assertEqual(self.client.get(reverse("sales_report")).status_code, 403)
        self.client.force_login(self.admin)
        r = self.client.get(reverse("sales_report"))
        s = r.context["summary"]
        paid_orders = sum(o.total_amount for o in PaymentOrder.objects.filter(status="paid"))
        self.assertEqual(s["paid"], paid_orders)
        self.assertEqual(s["income"] + s["payout"], s["paid"])
        self.assertEqual(s["income"], Decimal("300") + Decimal("250"))           # gold 5% + vip 5%
        row = next(r for r in r.context["event_rows"] if r["event"] == self.event)
        self.assertEqual(row["tickets"], 3)
        csv = self.client.get(reverse("sales_report") + "?export=csv")
        self.assertIn(b"Platform income", csv.content)
        self.assertEqual(self.client.get(reverse("sales_report") + f"?organizer={self.org.pk}&from=2000-01-01").status_code, 200)

    def test_only_super_admin_sets_event_commission(self):
        url = reverse("event_commission", args=[self.event.pk])
        self.client.force_login(self.org.user)
        self.assertEqual(self.client.post(url, {"commission": "1"}).status_code, 403)
        self.client.force_login(self.admin)
        self.client.post(url, {"commission": "8.5"})
        self.event.refresh_from_db()
        self.assertEqual(self.event.commission_percent, Decimal("8.50"))
        self.client.post(url, {"commission": "150"})                              # out of range: ignored
        self.event.refresh_from_db()
        self.assertEqual(self.event.commission_percent, Decimal("8.50"))
        self.client.post(url, {"commission": ""})                                 # empty = back to default
        self.event.refresh_from_db()
        self.assertIsNone(self.event.commission_percent)

    def test_super_admin_sets_rate_when_approving(self):
        e = Event.objects.create(name="New Gig", image="event_images/x.jpg", date=timezone.now() + timedelta(days=9),
                                 location="Ktm", category=self.cat, status=Event.STATUS_PENDING, organizer=self.org)
        self.client.force_login(self.admin)
        self.client.post(reverse("panel_action", args=["event", e.pk, "approve"]), {"commission": "6"})
        e.refresh_from_db()
        self.assertEqual((e.status, e.commission_percent), (Event.STATUS_APPROVED, Decimal("6.00")))

    def test_organizer_cannot_set_commission_and_sees_payout(self):
        self.client.force_login(self.org.user)
        r = self.client.get(reverse("organizer_event_edit", args=[self.event.pk]))
        self.assertContains(r, "MeroTicket commission for this event")
        self.assertNotContains(r, 'name="commission_percent"')
        self.buy([(self.gold, 2)], coupon=self.coupon(funded_by="platform"))
        r = self.client.get(reverse("organizer_reports"))
        self.assertEqual(r.context["totals"]["payout"], Decimal("5700"))          # platform coupon: no deduction
        r = self.client.get(reverse("organizer_dashboard"))
        self.assertEqual(r.context["stats"]["net"], Decimal("5700"))

    def test_organizer_coupons_are_organizer_funded_and_own_events_only(self):
        other = Organizer.objects.create(user=User.objects.create_user("o2", password="pw"), company_name="X", approved=True)
        theirs = Event.objects.create(name="Their Gig", image="event_images/x.jpg", date=timezone.now() + timedelta(days=9),
                                      location="Ktm", category=self.cat, status=Event.STATUS_APPROVED, organizer=other)
        self.client.force_login(self.org.user)
        data = {"code": "rock15", "event": self.event.pk, "discount_type": "percent", "discount_value": "15",
                "min_order_amount": "0", "start_date": "2026-01-01T00:00", "active": "on"}
        self.client.post(reverse("organizer_coupons"), {**data, "event": theirs.pk})
        self.assertFalse(Coupon.objects.filter(code="ROCK15").exists())           # not their event
        self.client.post(reverse("organizer_coupons"), {**data, "funded_by": "platform"})
        c = Coupon.objects.get(code="ROCK15")
        self.assertEqual((c.funded_by, c.organizer), ("organizer", self.org))     # can't make the platform pay
        self.client.post(reverse("organizer_coupon_toggle", args=[c.pk]))
        c.refresh_from_db()
        self.assertFalse(c.active)


# ---------------------------------------------------------------------------
# Refund rules per event, postponement, refund policy page, transfers, double charge
# ---------------------------------------------------------------------------
class RefundRulesTransferTests(Base):
    FMT = "%Y-%m-%dT%H:%M"

    def set_rule(self, policy, days=7, **extra):
        for k, v in {"refund_policy": policy, "refund_days": days, **extra}.items():
            setattr(self.event, k, v)
        self.event.save()

    def test_refund_rule_shown_and_enforced_with_snapshot(self):
        r = self.client.get(self.event.get_absolute_url())
        self.assertContains(r, "No refunds (except if the event is cancelled).")
        self.assertContains(r, "Tickets are non-transferable.")
        self.assertNotContains(r, "non-transferable and non-refundable")

        order, _ = self.make_paid_order(qty=1)                     # bought under "no refunds"
        self.assertFalse(order.can_request_refund)
        self.assertIn("non-refundable", order.refund_status["message"])
        self.set_rule(Event.REFUND_UNTIL_START)                   # organizer relaxes the rule later...
        order = PaymentOrder.objects.get(pk=order.pk)
        self.assertFalse(order.can_request_refund)                 # ...the booking keeps its own rule

        order2, _ = self.make_paid_order(qty=1)                    # bought under "until the event starts"
        self.assertTrue(order2.can_request_refund)
        self.set_rule(Event.REFUND_NONE)                           # stricter later: booking still refundable
        self.assertTrue(PaymentOrder.objects.get(pk=order2.pk).can_request_refund)

        self.set_rule(Event.REFUND_UNTIL_DAYS, days=15)            # event is in 10 days -> deadline passed
        order3, _ = self.make_paid_order(qty=1)
        self.assertFalse(order3.can_request_refund)
        self.assertIn("ended", order3.refund_status["message"])
        self.login()
        self.client.post(reverse("refund_request", args=[order3.public_id]), {"reason": "Cannot attend, sorry"})
        self.assertFalse(RefundRequest.objects.filter(order=order3).exists())

        cancel_event(self.event, "Storm")                          # cancelled -> always refundable
        self.assertTrue(PaymentOrder.objects.get(pk=order.pk).can_request_refund)

    def test_checkout_and_order_page_show_rule(self):
        self.set_rule(Event.REFUND_UNTIL_DAYS, days=3, allow_transfers=True)
        self.login()
        r = self.client.get(reverse("checkout") + f"?direct=1&tt_{self.gold.pk}=1")
        if r.status_code == 200:
            self.assertContains(r, "Refundable until 3 days before the event.")
        order, _ = self.make_paid_order(qty=1)
        r = self.client.get(order.get_absolute_url())
        self.assertContains(r, "Refund rule when you booked: Refundable until 3 days before the event.")
        self.assertContains(r, "Request refund")
        self.assertEqual(self.client.get(reverse("page", args=["refund-policy"])).status_code, 200)

    def test_organizer_reschedules_event(self):
        from django.core import mail
        org = Organizer.objects.create(user=User.objects.create_user("org@x.com", "org@x.com", "pw-12345678!"),
                                       company_name="Rockers", approved=True)
        self.event.organizer = org
        self.event.save()
        order, _ = self.make_paid_order(qty=1)                     # "no refunds" booking
        old_start, old_until = self.event.date, self.gold.valid_until
        new_start = timezone.localtime(old_start + timedelta(days=5))
        loc = lambda d: timezone.localtime(d).strftime(self.FMT)  # noqa: E731
        data = {
            "name": "Rock Night", "category": self.cat.pk, "description": "x", "date": new_start.strftime(self.FMT),
            "location": "Pokhara Stadium", "city": "Pokhara",
            "tt-TOTAL_FORMS": "2", "tt-INITIAL_FORMS": "2", "tt-MIN_NUM_FORMS": "1", "tt-MAX_NUM_FORMS": "1000",
            "tt-0-id": self.vip.pk, "tt-0-name": "VIP", "tt-0-price": "5000", "tt-0-limit": "5",
            "tt-0-max_per_order": "10", "tt-0-active": "on",
            "tt-0-valid_from": loc(self.vip.valid_from), "tt-0-valid_until": loc(self.vip.valid_until),
            "tt-1-id": self.gold.pk, "tt-1-name": "Gold", "tt-1-price": "3000", "tt-1-limit": "98",
            "tt-1-max_per_order": "10", "tt-1-active": "on",
            "tt-1-valid_from": loc(self.gold.valid_from), "tt-1-valid_until": loc(self.gold.valid_until),
            "change_message": "Moved because of rain.", "offer_refunds": "on", "save": "1",
        }
        self.client.force_login(org.user)
        mail.outbox.clear()
        r = self.client.post(reverse("organizer_event_edit", args=[self.event.pk]), data)
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.context["form"].errors)
        self.event.refresh_from_db()
        self.gold.refresh_from_db()
        self.assertEqual(self.event.rescheduled_from, old_start)
        self.assertEqual(self.gold.valid_until.replace(second=0, microsecond=0),
                         (old_until + timedelta(days=5)).replace(second=0, microsecond=0))  # entry window moved
        self.assertTrue(any("Rescheduled" in m.subject and "Moved because of rain." in m.body for m in mail.outbox))
        self.assertTrue(any("Pokhara Stadium" in m.body for m in mail.outbox))
        self.assertTrue(PaymentOrder.objects.get(pk=order.pk).can_request_refund)   # refund offered for the change
        self.assertContains(self.client.get(self.event.get_absolute_url()), "Rescheduled")

    def test_transfer_ticket(self):
        friend = User.objects.create_user("sita@example.com", "sita@example.com", "S3cure-pass!", first_name="Sita")
        order, tickets = self.make_paid_order(qty=2)
        t = tickets[0]
        old_payload = t.qr_payload
        self.login()
        url = reverse("ticket_transfer", args=[t.id])
        self.client.post(url, {"email": friend.email})              # not allowed for this event
        t.refresh_from_db()
        self.assertIsNone(t.transferred_at)

        self.set_rule(Event.REFUND_UNTIL_START, allow_transfers=True)
        self.client.post(url, {"email": "nobody@example.com"})      # no such account
        t.refresh_from_db()
        self.assertIsNone(t.transferred_at)
        self.client.post(url, {"email": friend.email})
        t.refresh_from_db()
        self.assertEqual((t.user, t.transferred_from, t.purchaser_email), (friend, self.user, friend.email))
        self.assertNotEqual(t.qr_payload, old_payload)               # new QR

        # Sender: copy hidden, download blocked, booking no longer refundable
        r = self.client.get(order.get_absolute_url())
        self.assertContains(r, "transferred to sita@example.com")
        self.assertEqual(self.client.get(reverse("ticket_pdf", args=[t.id])).status_code, 404)
        self.assertFalse(PaymentOrder.objects.get(pk=order.pk).can_request_refund)
        # Recipient: sees and downloads it
        self.client.force_login(friend)
        r = self.client.get(reverse("my_tickets"))
        self.assertContains(r, t.display_number)
        self.assertEqual(self.client.get(reverse("ticket_pdf", args=[t.id])).status_code, 200)
        # Gate: old QR refused, new QR admitted
        staff = User.objects.create_user("gate", password="pw", is_staff=True)
        self.client.force_login(staff)
        scan = lambda p: self.client.post(reverse("verify_ticket"), json.dumps({"qr_data": p}),  # noqa: E731
                                          content_type="application/json").json()["status"]
        self.assertEqual(scan(old_payload), "invalid")
        self.assertEqual(scan(t.qr_payload), "valid")

    def test_double_charge_is_flagged(self):
        order, _ = self.make_paid_order(qty=1)                     # paid with txn "TX1"
        result, _ = finalize_order(order.pk, "TX1", {"ok": True}, payment_method="khalti")   # same callback again
        self.assertEqual(result, "already")
        self.assertFalse(PaymentOrder.objects.get(pk=order.pk).needs_attention)
        result, _ = finalize_order(order.pk, "TX2", {"ok": True}, payment_method="khalti")   # a second payment
        self.assertEqual(result, "already")
        order = PaymentOrder.objects.get(pk=order.pk)
        self.assertTrue(order.needs_attention)
        self.assertIn("double charge", order.attention_reason)


class ManualRefundPayoutTests(Base):
    """Refunds per event, paid back outside the gateways and recorded: approve -> mark paid."""

    def setUp(self):
        super().setUp()
        now = timezone.now()
        self.event.refund_policy = Event.REFUND_UNTIL_START
        self.event.save()
        self.jazz = Event.objects.create(name="Jazz Eve", image="event_images/x.jpg", date=now + timedelta(days=8),
                                         status=Event.STATUS_APPROVED, refund_policy=Event.REFUND_UNTIL_START)
        self.jazz_tt = TicketType.objects.create(event=self.jazz, name="Entry", price=Decimal("1000"), limit=20,
                                                 valid_from=now - timedelta(hours=1), valid_until=now + timedelta(days=9))
        self.admin = User.objects.create_superuser("boss", "boss@example.com", "pw-12345678!")

    def two_event_order(self):
        order = create_order(lines=[(self.gold, 2, self.gold.price), (self.jazz_tt, 1, self.jazz_tt.price)],
                             name="Ram", phone="9800000000", email="ram@example.com", user=self.user)
        finalize_order(order.pk, "TXM", {"ok": True}, payment_method="khalti")
        return PaymentOrder.objects.get(pk=order.pk)

    def request(self, order, event, **extra):
        data = {"event": event.pk, "reason": "Cannot attend this one", "payout_method": "bank",
                "account_name": "Ram Thapa", "account_number": "0123456789", "bank_name": "NIC Asia, Thamel"}
        data.update(extra)
        return self.client.post(reverse("refund_request", args=[order.public_id]), data)

    def test_refund_one_event_of_a_multi_event_order_and_pay_it_manually(self):
        order = self.two_event_order()
        self.login()
        r = self.client.get(order.get_absolute_url())
        self.assertContains(r, "Rock Night")
        self.assertContains(r, "Jazz Eve")
        self.request(order, self.jazz, account_number="")                  # bank needs an account number
        self.assertFalse(RefundRequest.objects.exists())
        self.request(order, self.jazz)
        refund = RefundRequest.objects.get()
        self.assertEqual((refund.event, refund.amount, refund.tickets_count), (self.jazz, Decimal("1000"), 1))
        self.assertEqual((refund.payout_method, refund.account_number), ("bank", "0123456789"))
        self.request(order, self.jazz)                                     # one open request per event
        self.assertEqual(RefundRequest.objects.count(), 1)

        # Admin approves less (fee kept): only Jazz tickets are cancelled, Rock Night stays valid
        self.client.force_login(self.admin)
        url = reverse("panel_refunds")
        self.assertContains(self.client.get(url), "0123456789")
        self.client.post(url, {"refund": refund.pk, "action": "approve", "amount": "950", "note": "Rs 50 fee"})
        refund.refresh_from_db()
        self.assertEqual((refund.status, refund.approved_amount), ("approved", Decimal("950")))
        self.assertEqual(set(order.tickets.filter(ticket_type=self.jazz_tt).values_list("status", flat=True)), {"CANCELLED"})
        self.assertEqual(set(order.tickets.filter(ticket_type=self.gold).values_list("status", flat=True)), {"VALID"})
        order.refresh_from_db()
        self.assertEqual(order.status, "paid")                             # still has valid tickets
        self.assertEqual(TicketType.objects.get(pk=self.jazz_tt.pk).limit, 20)   # seat back on sale

        # Settlement of Jazz is blocked until the refund is paid out
        Event.objects.filter(pk=self.jazz.pk).update(date=timezone.now() - timedelta(days=1))
        self.client.post(reverse("event_settlement", args=[self.jazz.pk]), {"action": "complete"})
        self.assertFalse(Event.objects.get(pk=self.jazz.pk).is_completed)
        self.client.post(url, {"refund": refund.pk, "action": "paid", "amount": "950", "method": "bank",
                               "reference": "NIC-TRX-5512"})
        refund.refresh_from_db()
        self.assertEqual((refund.status, refund.paid_amount, refund.paid_reference, refund.paid_by),
                         ("paid", Decimal("950"), "NIC-TRX-5512", self.admin))
        self.assertTrue(mail.outbox and any("NIC-TRX-5512" in m.body for m in mail.outbox))
        self.client.post(reverse("event_settlement", args=[self.jazz.pk]), {"action": "complete"})
        jazz = Event.objects.get(pk=self.jazz.pk)
        self.assertTrue(jazz.is_completed)
        self.assertEqual(Decimal(jazz.settlement["refunds"]["paid"]["amount"]), Decimal("950"))
        # Rock Night's numbers are untouched by the Jazz refund
        rock = self.client.get(reverse("event_settlement", args=[self.event.pk])).context["s"]
        self.assertEqual((rock["online"]["tickets"], rock["refunds"]["paid"]["n"]), (2, 0))

        csv_text = self.client.get(url, {"export": "csv"}).content.decode()
        self.assertIn("NIC-TRX-5512", csv_text)
        self.assertIn("Jazz Eve", csv_text)
        # Customer sees it was paid with the reference
        self.login()
        self.assertContains(self.client.get(order.get_absolute_url()), "NIC-TRX-5512")

    def test_whole_order_becomes_refunded_when_every_event_is_refunded(self):
        order, _ = self.make_paid_order(qty=1)
        self.login()
        self.request(order, self.event, payout_method="cash", account_number="", bank_name="")
        refund = RefundRequest.objects.get()
        self.client.force_login(self.admin)
        self.client.post(reverse("panel_refunds"), {"refund": refund.pk, "action": "approve"})
        order.refresh_from_db()
        self.assertEqual(order.status, "refunded")
        refund.refresh_from_db()
        self.assertEqual(refund.approved_amount, Decimal("3000"))


class CommissionAtApprovalTests(Base):
    """Rate set when approving an organizer = default for their events; an event can get its own rate."""

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser("boss", "boss@example.com", "pw-12345678!")
        org_user = User.objects.create_user("org@example.com", "org@example.com", "pw-12345678!")
        self.org = Organizer.objects.create(user=org_user, company_name="Rock Co", approved=False)
        self.client.force_login(self.admin)

    def approve_org(self, rate):
        return self.client.post(reverse("panel_action", args=["organizer", self.org.pk, "approve"]), {"commission": rate})

    def approve_event(self, event, rate=""):
        Event.objects.filter(pk=event.pk).update(status=Event.STATUS_PENDING, organizer=self.org)
        return self.client.post(reverse("panel_action", args=["event", event.pk, "approve"]), {"commission": rate})

    def test_rate_at_organizer_approval_is_default_for_their_events(self):
        self.approve_org("abc")                                   # invalid: not approved
        self.org.refresh_from_db()
        self.assertFalse(self.org.approved)
        self.approve_org("8")
        self.org.refresh_from_db()
        self.assertTrue(self.org.approved)
        self.assertEqual(self.org.commission_percent, Decimal("8.00"))
        self.assertTrue(any("8%" in m.body for m in mail.outbox))   # organizer told their rate

        self.approve_event(self.event)                            # empty -> organizer's 8%
        self.event.refresh_from_db()
        self.assertIsNone(self.event.commission_percent)
        self.assertEqual((self.event.effective_commission, self.event.commission_source), (Decimal("8.00"), "organizer"))
        _, tickets = self.make_paid_order(qty=1)
        self.assertEqual(Decimal(tickets[0].commission_rate), Decimal("8.00"))

        self.approve_event(self.event, "12.5")                    # this event: its own rate
        self.event.refresh_from_db()
        self.assertEqual((self.event.effective_commission, self.event.commission_source), (Decimal("12.50"), "event"))
        self.approve_event(self.event, "150")                     # invalid: refused, rate unchanged
        self.event.refresh_from_db()
        self.assertEqual(self.event.status, Event.STATUS_PENDING)
        self.assertEqual(self.event.commission_percent, Decimal("12.50"))

    def test_empty_rate_uses_platform_default_and_staff_cannot_set_rates(self):
        staff = User.objects.create_user("mod", "mod@example.com", "pw-12345678!", is_staff=True)
        self.client.force_login(staff)
        self.approve_org("20")                                    # staff may approve, but not set a rate
        self.org.refresh_from_db()
        self.assertTrue(self.org.approved)
        self.assertIsNone(self.org.commission_percent)
        self.assertEqual(self.client.get(reverse("panel_organizers")).status_code, 403)

    def test_organizers_page_changes_rate_and_organizer_sees_it(self):
        self.approve_org("")
        url = reverse("panel_organizers")
        self.assertContains(self.client.get(url), "Rock Co")
        mail.outbox.clear()
        self.client.post(url, {"organizer": self.org.pk, "commission": "6.5"})
        self.org.refresh_from_db()
        self.assertEqual(self.org.commission_percent, Decimal("6.50"))
        self.assertTrue(any("6.5%" in m.body for m in mail.outbox))
        self.client.post(url, {"organizer": self.org.pk, "commission": ""})   # back to the platform default
        self.org.refresh_from_db()
        self.assertIsNone(self.org.commission_percent)

        self.client.post(url, {"organizer": self.org.pk, "commission": "7"})
        Event.objects.filter(pk=self.event.pk).update(organizer=self.org, commission_percent=Decimal("10"))
        self.client.force_login(self.org.user)
        self.assertContains(self.client.get(reverse("organizer_dashboard")), "Your commission rate: 7%")
        r = self.client.get(reverse("organizer_events"))
        self.assertContains(r, "10%")
        self.assertContains(r, "agreed for this event")


class TicketPhaseTabsTests(Base):
    """Phase tabs on the event page only show price changes that really happen."""

    def tabs(self):
        r = self.client.get(self.event.get_absolute_url())
        return [(p["name"], p["state"]) for p in r.context["phases"]], r

    def test_no_price_change_no_tabs(self):
        tabs, r = self.tabs()
        self.assertEqual(tabs, [])
        self.assertNotContains(r, "TICKET PHASE")
        self.assertNotContains(r, "Door Sale")

    def test_early_bird_then_regular_price(self):
        until = timezone.now() + timedelta(days=3)
        TicketType.objects.filter(pk=self.gold.pk).update(early_bird_price=Decimal("2500"), early_bird_until=until)
        tabs, r = self.tabs()
        self.assertEqual(tabs, [("Early Bird", "Active"), ("Regular price", "Upcoming")])
        self.assertContains(r, "Early-bird price ends on")
        self.assertNotContains(r, "Phase II")
        TicketType.objects.filter(pk=self.gold.pk).update(early_bird_until=timezone.now() - timedelta(hours=1))
        tabs, _ = self.tabs()
        self.assertEqual(tabs, [("Early Bird", "Ended"), ("Regular price", "Active")])


# ---------------------------------------------------------------------------
# Price phases with their own seats: Early Bird sells out -> Phase 1 starts by itself
# ---------------------------------------------------------------------------
class PhaseSeatTests(Base):
    FMT = "%Y-%m-%dT%H:%M"

    def setUp(self):
        super().setUp()
        from .models import PhasePrice, PricePhase
        self.PhasePrice = PhasePrice
        org_user = User.objects.create_user("org@example.com", "org@example.com", "pw-12345678!")
        self.org = Organizer.objects.create(user=org_user, company_name="Rock Co", approved=True)
        Event.objects.filter(pk=self.event.pk).update(organizer=self.org)
        TicketType.objects.filter(pk=self.gold.pk).update(limit=100, max_per_order=50)
        now = timezone.now()
        # Early Bird 20 seats, Phase 1 30 seats (no date: only after sell-out), Phase 2 rest (date far away)
        self.eb = PricePhase.objects.create(event=self.event, name="Early Bird", position=0, starts_at=now - timedelta(days=1))
        self.p1 = PricePhase.objects.create(event=self.event, name="Phase 1", position=1, starts_at=None)
        self.p2 = PricePhase.objects.create(event=self.event, name="Phase 2", position=2, starts_at=now + timedelta(days=8))
        self.gold_eb = PhasePrice.objects.create(phase=self.eb, ticket_type=self.gold, price=Decimal("500"), quantity=20)
        self.gold_p1 = PhasePrice.objects.create(phase=self.p1, ticket_type=self.gold, price=Decimal("700"), quantity=30)
        PhasePrice.objects.create(phase=self.p2, ticket_type=self.gold, price=Decimal("900"))
        self.vip_eb = PhasePrice.objects.create(phase=self.eb, ticket_type=self.vip, price=Decimal("1500"), quantity=2)
        PhasePrice.objects.create(phase=self.p1, ticket_type=self.vip, price=Decimal("2000"), quantity=2)
        PhasePrice.objects.create(phase=self.p2, ticket_type=self.vip, price=Decimal("2500"))

    def gold_now(self):
        return TicketType.objects.get(pk=self.gold.pk)

    def buy(self, tt, qty):
        from .services import build_lines
        tt = TicketType.objects.get(pk=tt.pk)
        with self.captureOnCommitCallbacks(execute=True):   # seat alerts run after the order commits
            return create_order(lines=build_lines([(tt, qty)]), name="A", phone="9800000000", email="a@x.com")

    def test_early_bird_sell_out_starts_phase_1_immediately(self):
        self.assertEqual(self.gold_now().current_price, Decimal("500"))
        order = self.buy(self.gold, 10)
        self.assertEqual(order.items.get().phase_price_id, self.gold_eb.pk)
        self.buy(self.gold, 10)                                  # last Early Bird seats
        gold = self.gold_now()
        self.assertEqual(gold.current_price, Decimal("700"))     # Phase 1, though it has no date
        self.assertEqual(gold.active_phase_price.phase.name, "Phase 1")
        self.assertEqual(gold.available_now, 30)
        self.assertEqual(gold.limit, 80)

    def test_each_ticket_type_moves_on_by_itself(self):
        self.buy(self.vip, 2)                                    # VIP Early Bird sold out
        self.assertEqual(TicketType.objects.get(pk=self.vip.pk).current_price, Decimal("2000"))
        self.assertEqual(self.gold_now().current_price, Decimal("500"))  # Gold still Early Bird
        self.assertEqual(Event.objects.get(pk=self.event.pk).current_phase.name, "Early Bird")

    def test_cannot_buy_more_than_left_in_phase(self):
        from .services import OrderError, build_lines
        self.buy(self.gold, 17)
        with self.assertRaisesMessage(OrderError, "Only 3 'Gold' tickets are left at the Early Bird price"):
            build_lines([(self.gold_now(), 5)])
        self.buy(self.gold, 3)                                   # exactly what is left works

    def test_price_change_during_checkout_is_caught(self):
        from .services import OrderError, build_lines
        stale = build_lines([(self.gold_now(), 2)])              # customer saw Rs 500
        self.buy(self.gold, 20)                                  # meanwhile Early Bird sold out
        with self.assertRaisesMessage(OrderError, "just changed to Rs 700"):
            create_order(lines=stale, name="B", phone="9800000000", email="b@x.com")
        self.assertEqual(self.gold_now().limit, 80)              # nothing was taken

    def test_abandoned_checkout_returns_seats_while_phase_still_selling(self):
        from .services import release_hold
        order = self.buy(self.gold, 5)
        release_hold(order)
        self.gold_eb.refresh_from_db()
        self.assertEqual(self.gold_eb.taken, 0)
        self.assertEqual(self.gold_now().available_now, 20)

    def test_sold_out_phase_does_not_reopen_when_a_hold_expires(self):
        from .services import release_hold
        abandoned = self.buy(self.gold, 5)
        self.buy(self.gold, 15)                                  # Early Bird now sold out -> Phase 1
        release_hold(abandoned)
        self.gold_eb.refresh_from_db()
        self.assertEqual(self.gold_eb.taken, 20)
        gold = self.gold_now()
        self.assertEqual(gold.current_price, Decimal("700"))     # stays on Phase 1
        self.assertEqual(gold.limit, 85)                         # the 5 seats went back to the ticket

    def test_paid_order_keeps_its_price_and_counts_phase_seats(self):
        order = self.buy(self.gold, 4)
        result, tickets = finalize_order(order.pk, "TX9", {"ok": True}, payment_method="khalti")
        self.assertEqual(result, "ok")
        self.assertEqual({t.price_paid for t in tickets}, {Decimal("500")})
        self.gold_eb.refresh_from_db()
        self.assertEqual(self.gold_eb.taken, 4)

    def test_all_phases_sold_out_means_sold_out(self):
        from .services import OrderError, build_lines
        self.PhasePrice.objects.filter(phase=self.p2, ticket_type=self.vip).update(quantity=1)
        self.buy(self.vip, 2); self.buy(self.vip, 2); self.buy(self.vip, 1)
        vip = TicketType.objects.get(pk=self.vip.pk)
        self.assertTrue(vip.phases_sold_out)
        self.assertFalse(vip.is_on_sale)
        with self.assertRaises(OrderError):
            build_lines([(vip, 1)])

    def test_organizer_gets_low_seat_and_sold_out_emails_once(self):
        mail.outbox.clear()
        self.buy(self.gold, 9)                                   # 11 left: no alert yet
        self.assertEqual(mail.outbox, [])
        self.buy(self.gold, 1)                                   # 10 left
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Only 10 Early Bird seats left", mail.outbox[0].subject)
        self.assertIn("Phase 1 starts automatically at Rs 700", mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, ["org@example.com"])
        self.buy(self.gold, 2)                                   # 8 left: no repeat
        self.assertEqual(len(mail.outbox), 1)
        self.buy(self.gold, 8)                                   # sold out
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Early Bird sold out", mail.outbox[1].subject)
        self.assertIn("Phase 1 is now on sale at Rs 700", mail.outbox[1].body)
        self.assertTrue(Notification.objects.filter(user=self.org.user, title__contains="Early Bird sold out").exists())

    def test_ticket_type_low_seat_email(self):
        mail.outbox.clear()
        TicketType.objects.filter(pk=self.gold.pk).update(limit=12)
        self.PhasePrice.objects.filter(ticket_type=self.gold).update(quantity=None)
        self.buy(self.gold, 2)
        self.assertTrue(any("Only 10 seats left: Gold" in m.subject for m in mail.outbox))

    def test_event_page_shows_phase_and_seats_left(self):
        self.buy(self.gold, 5)
        page = self.client.get(self.event.get_absolute_url())
        self.assertContains(page, "only 15 left at this price")
        self.assertContains(page, "after sell-out")

    # --- organizer form ----------------------------------------------------
    def _post(self, grid, gold_limit="100"):
        self.client.force_login(self.org.user)
        start = timezone.localtime(timezone.now() + timedelta(days=20))
        data = {
            "name": "Rock Night", "category": self.cat.pk, "description": "x", "date": start.strftime(self.FMT),
            "location": "Kathmandu", "city": "Kathmandu",
            "tt-TOTAL_FORMS": "2", "tt-INITIAL_FORMS": "2", "tt-MIN_NUM_FORMS": "1", "tt-MAX_NUM_FORMS": "1000",
            "tt-0-id": self.vip.pk, "tt-0-name": "VIP", "tt-0-price": "", "tt-0-limit": "5", "tt-0-max_per_order": "10",
            "tt-0-active": "on",
            "tt-1-id": self.gold.pk, "tt-1-name": "Gold", "tt-1-price": "", "tt-1-limit": gold_limit,
            "tt-1-max_per_order": "10", "tt-1-active": "on", "save": "1",
        }
        data.update(grid)
        return self.client.post(reverse("organizer_event_edit", args=[self.event.pk]), data)

    def _grid(self, rows):
        grid = {"ph-TOTAL": str(len(rows))}
        for i, (name, starts, vip, vip_q, gold, gold_q) in enumerate(rows):
            grid.update({f"ph-{i}-name": name, f"ph-{i}-starts": starts, f"ph-{i}-p-0": vip, f"ph-{i}-q-0": vip_q,
                         f"ph-{i}-p-1": gold, f"ph-{i}-q-1": gold_q})
        return grid

    def test_organizer_adds_early_bird_seats_and_sold_count_is_kept(self):
        self.buy(self.gold, 20)                                  # Early Bird sold out
        self.assertEqual(self.gold_now().current_price, Decimal("700"))
        eb_start = timezone.localtime(self.eb.starts_at).strftime(self.FMT)
        p2_start = timezone.localtime(self.p2.starts_at).strftime(self.FMT)
        r = self._post(self._grid([("Early Bird", eb_start, "1500", "2", "500", "30"),   # 20 -> 30 seats
                                   ("Phase 1", "", "2000", "2", "700", "30"),
                                   ("Phase 2", p2_start, "2500", "", "900", "")]), gold_limit="80")
        self.assertEqual(r.status_code, 302, r.context and (r.context["phase_errors"], r.context["formset"].errors))
        eb = self.PhasePrice.objects.get(phase__name="Early Bird", ticket_type=self.gold)
        self.assertEqual((eb.quantity, eb.taken), (30, 20))
        gold = self.gold_now()
        self.assertEqual(gold.current_price, Decimal("500"))     # Early Bird open again with 10 seats
        self.assertEqual(gold.available_now, 10)

    def test_phase_without_date_needs_seats_in_the_phase_before(self):
        now = timezone.localtime(timezone.now()).strftime(self.FMT)
        r = self._post(self._grid([("Early Bird", now, "1500", "", "500", "20"),
                                   ("Phase 1", "", "2000", "", "700", "")]))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(any("no seat count for 'VIP'" in e for e in r.context["phase_errors"]))

    def test_one_fixed_price_ticket_alongside_phases(self):
        # Option A: VIP column left empty, VIP sold at the price on its card; Gold goes through phases
        r = self._post(dict(self._grid([("Early Bird", "", "", "", "200", "20"),
                                        ("Phase 1", "", "", "", "500", "30"),
                                        ("Phase 2", "", "", "", "800", "")]), **{"tt-0-price": "2000"}))
        self.assertEqual(r.status_code, 302, r.context and (r.context["phase_errors"], r.context["formset"].errors))
        vip = TicketType.objects.get(pk=self.vip.pk)
        self.assertEqual(vip.price, Decimal("2000"))
        self.assertFalse(self.PhasePrice.objects.filter(ticket_type=vip).exists())
        self.assertEqual(vip.current_price, Decimal("2000"))
        self.assertTrue(vip.is_on_sale)
        self.assertEqual(self.gold_now().current_price, Decimal("200"))
        page = self.client.get(self.event.get_absolute_url())
        self.assertContains(page, "Rs. 2,000")

    def test_ticket_can_skip_early_bird(self):
        # Option B: VIP has no Early Bird price, so its first phase (Phase 1, no date) is on sale at once
        r = self._post(self._grid([("Early Bird", "", "", "", "200", "20"),
                                   ("Phase 1", "", "2000", "2", "500", "30"),
                                   ("Phase 2", "", "2500", "", "800", "")]))
        self.assertEqual(r.status_code, 302, r.context and (r.context["phase_errors"], r.context["formset"].errors))
        vip = TicketType.objects.get(pk=self.vip.pk)
        self.assertEqual(vip.current_price, Decimal("2000"))
        self.assertEqual(vip.available_now, 2)
        self.assertFalse(self.PhasePrice.objects.filter(ticket_type=vip, phase__name="Early Bird").exists())
        self.buy(self.vip, 2)
        self.assertEqual(TicketType.objects.get(pk=self.vip.pk).current_price, Decimal("2500"))

    def test_last_phase_always_sells_all_remaining_seats(self):
        r = self._post(self._grid([("Early Bird", "", "1500", "2", "500", "20"),
                                   ("Phase 1", "", "2000", "1", "700", "50")]))   # seats typed in last phase
        self.assertEqual(r.status_code, 302, r.context and r.context["phase_errors"])
        last = self.PhasePrice.objects.get(phase__name="Phase 1", ticket_type=self.gold)
        self.assertIsNone(last.quantity)

    def test_phase_seats_must_fit_seats_available(self):
        now = timezone.localtime(timezone.now()).strftime(self.FMT)
        r = self._post(self._grid([("Early Bird", now, "1500", "2", "500", "60"),
                                   ("Phase 1", "", "2000", "2", "700", "60"),
                                   ("Phase 2", "", "2500", "", "900", "")]), gold_limit="100")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(any("add up to 120" in e for e in r.context["phase_errors"]))
