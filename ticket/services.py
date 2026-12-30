"""Business logic shared by views, admin and management commands."""

import logging
import secrets
import uuid
from email.mime.image import MIMEImage
from functools import lru_cache
from html import escape
from pathlib import Path
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

import qrcode
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Greatest
from django.urls import reverse
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from .models import (
    CartItem, Coupon, Notification, OfflineBatch, OrderItem, PaymentOrder, PhasePrice, Ticket, TicketCounter,
    TicketType,
)

logger = logging.getLogger("ticket")

BRAND_DARK = colors.HexColor("#141414")    # logo outline colour
BRAND_ACCENT = colors.HexColor("#FFC20E")  # logo yellow

BRAND_DIR = Path(__file__).resolve().parent / "static" / "images" / "brand"
LOGO_PNG = BRAND_DIR / "meroticket-logo.png"              # 1600 x 766, transparent background
LOGO_EMAIL_PNG = BRAND_DIR / "meroticket-logo-email.png"  # small copy embedded in emails
LOGO_RATIO = 766 / 1600


@lru_cache(maxsize=None)
def _brand_bytes(path):
    try:
        return Path(path).read_bytes()
    except OSError:
        logger.warning("Brand image missing: %s", path)
        return b""


class OrderError(Exception):
    pass


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------
def build_lines(raw_lines):
    """Validate [(ticket_type, qty)] and return [(tt, qty, unit_price)]."""
    lines = []
    for tt, qty in raw_lines:
        qty = int(qty)
        if qty < 1:
            raise OrderError("Quantity must be at least 1.")
        if not tt.is_on_sale:
            raise OrderError(f"'{tt.name}' for {tt.event.name} is not available for booking.")
        if qty > tt.available_now:
            raise OrderError(not_enough_message(tt))
        if qty > tt.max_per_order:
            raise OrderError(f"You can buy at most {tt.max_per_order} '{tt.name}' tickets per order.")
        lines.append((tt, qty, tt.current_price))
    if not lines:
        raise OrderError("Your order is empty.")
    return lines


def price_lines(lines, coupon=None):
    subtotal = sum((price * qty for _, qty, price in lines), Decimal("0"))
    discount = Decimal("0")
    if coupon:
        ok, _ = coupon.validate(subtotal, {tt.event_id for tt, _, _ in lines})
        if ok:
            discount = coupon.discount_for(subtotal)
        else:
            coupon = None
    return subtotal, discount, subtotal - discount, coupon


CENT = Decimal("0.01")


def money_split(units, coupon=None, discount=0):
    """Money fields for each ticket of an order, fixed at the moment of sale.

    units: [(ticket_type with .event, unit price)], one entry per ticket.
    The order's coupon discount is spread over the tickets it applies to (all, or only the
    coupon's event) in proportion to price; who pays it follows the coupon's funding.
    Commission is the event's current rate on the ticket price.
    """
    discount = Decimal(discount or 0)
    n = len(units)
    shares = [Decimal("0")] * n
    if discount > 0 and n:
        eligible = [i for i, (tt, _) in enumerate(units)
                    if not (coupon and coupon.event_id) or tt.event_id == coupon.event_id]
        total = sum((Decimal(units[i][1]) for i in eligible), Decimal("0"))
        if total > 0:
            given = Decimal("0")
            for i in eligible[:-1]:
                shares[i] = (discount * Decimal(units[i][1]) / total).quantize(CENT)
                given += shares[i]
            shares[eligible[-1]] = discount - given  # rounding pennies on the last one
    out = []
    for (tt, price), share in zip(units, shares):
        rate = tt.event.effective_commission
        out.append({
            "discount_amount": share,
            "platform_discount": coupon.platform_part(share) if coupon else share,
            "commission_rate": rate,
            "commission_amount": (Decimal(price) * rate / 100).quantize(CENT),
        })
    return out


MONEY_FIELDS = ("tickets", "gross", "discount", "platform_discount", "organizer_discount", "paid",
                "commission", "income", "payout")


def money_aggregates():
    """Aggregate expressions over Ticket rows (online, paid) - used by every money report."""
    from django.db.models import Count, Sum, Value
    from django.db.models.functions import Coalesce
    zero = Value(Decimal("0"))
    return {
        "tickets": Count("id"),
        "gross": Coalesce(Sum("price_paid"), zero),
        "discount": Coalesce(Sum("discount_amount"), zero),
        "platform_discount": Coalesce(Sum("platform_discount"), zero),
        "commission": Coalesce(Sum("commission_amount"), zero),
    }


def finish_money(row):
    """Add the derived figures to an aggregated row (dict)."""
    row = dict(row)
    for k in ("gross", "discount", "platform_discount", "commission"):
        row[k] = Decimal(row.get(k) or 0)
    row["organizer_discount"] = row["discount"] - row["platform_discount"]
    row["paid"] = row["gross"] - row["discount"]                       # what customers actually paid
    row["income"] = row["commission"] - row["platform_discount"]       # what MeroTicket keeps
    row["payout"] = row["gross"] - row["commission"] - row["organizer_discount"]  # owed to the organizer
    return row


def money_totals(tickets):
    """Totals for a queryset of tickets (pass online, paid tickets)."""
    return finish_money(tickets.aggregate(**money_aggregates()))


def sold_tickets():
    """Online tickets that count as sales (paid and not refunded)."""
    return Ticket.objects.filter(payment_status="PAID", source=Ticket.SOURCE_ONLINE)


def create_order(*, lines, name, phone, email, user=None, coupon=None, from_cart=False):
    subtotal, discount, total, coupon = price_lines(lines, coupon)
    if total <= 0:
        raise OrderError("Order total must be greater than zero.")
    with transaction.atomic():
        phase_of = _take_stock([(tt.pk, qty) for tt, qty, _ in lines],
                               expected_prices={tt.pk: price for tt, _, price in lines})
        order = PaymentOrder.objects.create(
            purchase_order_id=f"ORDER-{uuid.uuid4().hex[:12].upper()}",
            user=user if user and user.is_authenticated else None,
            name=name, phone=phone, email=email,
            subtotal=subtotal, discount=discount, total_amount=total,
            coupon=coupon, from_cart=from_cart,
            # Legacy fields: first line
            ticket_type=lines[0][0], quantity=sum(q for _, q, _ in lines),
            stock_held=True, hold_expires_at=timezone.now() + HOLD_DURATION,
            refund_terms={str(tt.event_id): {"policy": tt.event.refund_policy, "days": tt.event.refund_days}
                          for tt, _, _ in lines},
        )
        OrderItem.objects.bulk_create([
            OrderItem(order=order, ticket_type=tt, quantity=qty, unit_price=price, phase_price_id=phase_of.get(tt.pk))
            for tt, qty, price in lines
        ])
        tt_ids = [tt.pk for tt, _, _ in lines]
        transaction.on_commit(lambda: check_seat_alerts(tt_ids))
    return order


# ---------------------------------------------------------------------------
# Seat holds: seats are reserved while the customer pays
# ---------------------------------------------------------------------------
HOLD_DURATION = timedelta(minutes=30)


def not_enough_message(t):
    """Why `t` cannot be bought in the asked quantity (phase seats or overall seats)."""
    if t.available_now <= 0:
        return f"Sorry, '{t.name}' tickets for {t.event.name} are sold out."
    pp = t.active_phase_price
    if pp is not None and pp.seats_left is not None and pp.seats_left < t.limit:
        return (f"Only {t.available_now} '{t.name}' tickets are left at the {pp.phase.name} price "
                f"(Rs {pp.price:,.0f}). Choose {t.available_now} or fewer - the rest can be bought at "
                f"the next price once they are gone.")
    return f"Sorry, only {t.available_now} '{t.name}' tickets are left for {t.event.name}. Please choose fewer."


def _take_stock(pairs, expected_prices=None):
    """Atomically reserve [(ticket_type_id, qty)] or raise OrderError. Call inside a transaction.

    With price phases the seats also come out of the active phase. `expected_prices` (new orders)
    is the price the customer saw: if a phase sold out or started meanwhile, the order is stopped
    so they can review the new price. Returns {ticket_type_id: phase_price_id or None}."""
    ids = [p for p, _ in pairs]
    locked = {t.pk: t for t in TicketType.objects.select_for_update().select_related("event").filter(pk__in=ids)}
    list(PhasePrice.objects.select_for_update().filter(ticket_type_id__in=ids))  # lock phase counters
    phase_of = {}
    for tt_id, qty in pairs:
        t = locked[tt_id]
        if expected_prices is not None and t.phase_rows:
            if t.phases_sold_out:
                raise OrderError(f"Sorry, '{t.name}' tickets for {t.event.name} are sold out.")
            pp = t.active_phase_price
            want = expected_prices.get(tt_id)
            if want is not None and Decimal(want) != pp.price:
                raise OrderError(f"The price of '{t.name}' just changed to Rs {pp.price:,.0f} "
                                 f"({pp.phase.name} is now on sale). Please check your order and try again.")
            if qty > t.available_now:
                raise OrderError(not_enough_message(t))
            phase_of[tt_id] = pp.pk
        elif t.limit < qty:
            raise OrderError(f"Sorry, not enough '{t.name}' tickets available for {t.event.name}. Please choose fewer.")
    for tt_id, qty in pairs:
        TicketType.objects.filter(pk=tt_id).update(limit=F("limit") - qty)
        if phase_of.get(tt_id):
            PhasePrice.objects.filter(pk=phase_of[tt_id]).update(taken=F("taken") + qty)
    return phase_of


def _order_pairs(order):
    return [(tt.pk, qty) for tt, qty, _ in order.get_lines()]


def _phase_items(order):
    return [(i.phase_price_id, i.quantity) for i in order.items.all() if i.phase_price_id]


def _retake_phase_seats(order):
    """Seats of an order that come back after its hold had been released count for its phase again
    (the customer keeps the price they checked out with)."""
    for pp_id, qty in _phase_items(order):
        PhasePrice.objects.filter(pk=pp_id).update(taken=F("taken") + qty)


def _return_phase_seats(order):
    """Give an abandoned order's seats back to its phase - but only while that phase is still selling.
    Once a phase sold out and the next one started, it stays closed; the seats go back to the ticket's
    overall pool and are sold at the current price."""
    for pp_id, qty in _phase_items(order):
        pp = PhasePrice.objects.filter(pk=pp_id).first()
        if pp and not pp.is_sold_out:
            PhasePrice.objects.filter(pk=pp_id).update(taken=Greatest(F("taken") - qty, 0))


def ensure_hold(order):
    """Make sure an unpaid order has its seats reserved (re-reserve after expiry). Raises OrderError."""
    with transaction.atomic():
        po = PaymentOrder.objects.select_for_update().get(pk=order.pk)
        if po.is_verified:
            return po
        if not po.stock_held:
            _take_stock(_order_pairs(po))
            _retake_phase_seats(po)
            po.stock_held = True
        po.hold_expires_at = timezone.now() + HOLD_DURATION
        po.save(update_fields=["stock_held", "hold_expires_at"])
    order.stock_held, order.hold_expires_at = po.stock_held, po.hold_expires_at
    return po


def release_hold(order):
    """Give held seats back (unpaid order abandoned / payment failed)."""
    with transaction.atomic():
        po = PaymentOrder.objects.select_for_update().get(pk=order.pk)
        if po.is_verified or not po.stock_held:
            return False
        for tt_id, qty in _order_pairs(po):
            TicketType.objects.filter(pk=tt_id).update(limit=F("limit") + qty)
        _return_phase_seats(po)
        po.stock_held = False
        po.save(update_fields=["stock_held"])
    order.stock_held = False
    return True


# ---------------------------------------------------------------------------
# Audit log & problem flags
# ---------------------------------------------------------------------------
def log_payment(order, gateway, event, reference="", status="", amount=None, payload=None):
    from .models import PaymentLog
    try:
        return PaymentLog.objects.create(order=order, gateway=gateway or "?", event=event,
                                         reference=str(reference or "")[:100], status=str(status or "")[:40],
                                         amount=amount, payload=payload)
    except Exception:
        logger.exception("Could not write payment log for %s", order.pk)


def flag_attention(order, reason):
    """Mark an order for manual follow-up (usually a refund) and alert the site email."""
    stamp = timezone.localtime().strftime("%Y-%m-%d %H:%M")
    po = PaymentOrder.objects.get(pk=order.pk)
    if reason in po.attention_reason:
        return
    po.needs_attention = True
    po.attention_reason = (po.attention_reason + "\n" + f"[{stamp}] {reason}").strip()
    po.save(update_fields=["needs_attention", "attention_reason"])
    order.needs_attention, order.attention_reason = True, po.attention_reason
    logger.error("ORDER NEEDS ATTENTION %s: %s", order.purchase_order_id, reason)
    try:
        from .models import SiteSettings
        site = SiteSettings.objects.first()
        to = [site.email] if site and site.email else []
        send_mail_safe(f"[MeroTicket] Action needed: {order.purchase_order_id}",
                       f"{reason}\n\nCustomer: {order.name} / {order.phone} / {order.email}\n"
                       f"Amount: Rs. {order.amount_due}\nOrder: {order.purchase_order_id}", to)
    except Exception:
        logger.exception("Could not send attention email")


# ---------------------------------------------------------------------------
# Finalisation (after a verified payment)
# ---------------------------------------------------------------------------
def finalize_order(order_id, transaction_id, raw_response, payment_method=None):
    """
    Mark an order paid and issue tickets exactly once.

    Returns ("ok", tickets) | ("already", tickets) | ("error", []).
    Once money is received tickets are ALWAYS issued. If seats ran out (rare: the seat hold
    had expired) the order is issued anyway and flagged for the admin.
    The order row is locked so concurrent callbacks/polls cannot double-issue.
    """
    tickets = []
    problems = []
    try:
        with transaction.atomic():
            po = PaymentOrder.objects.select_for_update().get(pk=order_id)
            if po.is_verified:
                if transaction_id and po.transaction_id and str(transaction_id) != str(po.transaction_id):
                    flag_attention(po, f"Possible double charge: second payment (txn {transaction_id}) received "
                                       f"for an order already paid with txn {po.transaction_id}. "
                                       f"Refund the duplicate payment.")
                    log_payment(po, payment_method or po.payment_method, "duplicate_payment", transaction_id,
                                "flagged", payload=raw_response if isinstance(raw_response, dict) else None)
                return "already", list(po.tickets.all())

            lines = po.get_lines()
            tt_ids = [tt.pk for tt, _, _ in lines]
            locked = {t.pk: t for t in TicketType.objects.select_for_update().select_related("event")
                      .filter(pk__in=tt_ids)}

            for tt, qty, _ in lines:
                t = locked[tt.pk]
                if not po.stock_held:
                    take = min(t.limit, qty)
                    t.limit -= take
                    if take < qty:
                        problems.append(f"Oversold '{t.name}' ({t.event.name}) by {qty - take} - seat hold had expired.")
                t.sold = (t.sold or 0) + qty
                t.save(update_fields=["limit", "sold"])
                if t.event.status == "cancelled":
                    problems.append(f"Paid for cancelled event '{t.event.name}' - refund required.")
            if not po.stock_held:
                _retake_phase_seats(po)
            po.stock_held = False

            po.is_verified = True
            po.verified_at = timezone.now()
            po.status = PaymentOrder.STATUS_PAID
            po.raw_response = raw_response
            po.transaction_id = transaction_id
            if payment_method:
                po.payment_method = payment_method
            po.save()

            if po.coupon_id:
                Coupon.objects.filter(pk=po.coupon_id).update(used_count=F("used_count") + 1)

            units = [(locked[tt.pk], price) for tt, qty, price in lines for _ in range(qty)]
            splits = money_split(units, po.coupon, po.discount)
            for (tt, price), split in zip(units, splits):
                tickets.append(Ticket.objects.create(
                    ticket_type=tt,
                    order=po,
                    user=po.user,
                    ticket_number=TicketCounter.next_number(),
                    price_paid=price,
                    purchaser_name=po.name,
                    purchaser_phone=po.phone,
                    purchaser_email=po.email,
                    payment_status="PAID",
                    khalti_ref=transaction_id if po.payment_method == "khalti" else "",
                    status="CANCELLED" if tt.event.status == "cancelled" else "VALID",
                    **split,
                ))

            if po.from_cart and po.user_id:
                CartItem.objects.filter(cart__user_id=po.user_id, ticket_type_id__in=tt_ids).delete()
    except Exception as exc:
        logger.exception("Error finalising order %s", order_id)
        try:
            o = PaymentOrder.objects.get(pk=order_id)
            log_payment(o, payment_method or o.payment_method, "issue_error", transaction_id, "error",
                        payload={"error": str(exc)[:500]})
            flag_attention(o, f"Payment received (txn {transaction_id}) but issuing tickets failed: {exc}. "
                              f"Use 'Retry issuing tickets' in the admin.")
        except Exception:
            logger.exception("Could not flag order %s", order_id)
        return "error", []

    log_payment(po, po.payment_method, "tickets_issued", transaction_id, "ok",
                amount=po.amount_due, payload={"tickets": len(tickets)})
    check_seat_alerts(tt_ids)
    for problem in problems:
        flag_attention(po, problem)

    for t in tickets:
        try:
            generate_ticket_assets(t)
        except Exception:
            logger.exception("Failed generating assets for ticket %s", t.pk)

    if po.user_id:
        notify(po.user, "Booking confirmed 🎉",
               f"Your booking {po.purchase_order_id} for {', '.join(e.name for e in po.events)} is confirmed.",
               link=po.get_absolute_url())
    send_tickets_email(po, tickets)
    return "ok", tickets


# ---------------------------------------------------------------------------
# Ticket assets
# ---------------------------------------------------------------------------
def qr_png_bytes(data, box_size=10):
    qr = qrcode.QRCode(box_size=box_size, border=2)
    # optimize=0: one encoding mode for the whole text. The library's mixed-mode optimiser crashes
    # ("glog(0)") on some long digit-heavy texts, such as FonePay QR payloads.
    qr.add_data(data, optimize=0)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _draw_ticket_page(c, ticket):
    w, h = A4
    tt = ticket.ticket_type
    event = tt.event
    local_date = timezone.localtime(event.date)

    # Header band
    c.setFillColor(BRAND_DARK)
    c.rect(0, h - 110, w, 110, stroke=0, fill=1)
    c.setFillColor(BRAND_ACCENT)
    c.rect(0, h - 116, w, 6, stroke=0, fill=1)
    logo = _brand_bytes(LOGO_PNG)
    if logo:
        logo_w = 170
        c.drawImage(ImageReader(BytesIO(logo)), 32, h - 100, width=logo_w, height=logo_w * LOGO_RATIO, mask="auto")
    else:  # fallback if the logo file is missing
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 26)
        c.drawString(40, h - 60, "MERO TICKET")
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 18)
    c.drawRightString(w - 40, h - 50, "E-TICKET")
    c.setFont("Helvetica", 10)
    c.setFillColor(BRAND_ACCENT)
    c.drawRightString(w - 40, h - 70, "Present this QR code at the entrance")

    # Event block
    y = h - 170
    c.setFillColor(BRAND_DARK)
    c.setFont("Helvetica-Bold", 20)
    c.drawString(40, y, event.name[:48])
    y -= 30
    c.setFont("Helvetica", 12)
    rows = [
        ("Ticket No.", ticket.display_number),
        ("Ticket type", tt.name),
        ("Date", local_date.strftime("%A, %d %B %Y")),
        ("Time", local_date.strftime("%I:%M %p")),
        ("Venue", (event.location or "-")[:60]),
        ("Holder", (ticket.purchaser_name or "-")[:40]),
        ("Phone", ticket.purchaser_phone or "-"),
        ("Price paid", f"Rs. {ticket.effective_price:,.0f}"),
    ]
    if ticket.order_id:
        rows.append(("Order", ticket.order.purchase_order_id))
    for label, value in rows:
        c.setFillColor(colors.HexColor("#666666"))
        c.drawString(40, y, label)
        c.setFillColor(BRAND_DARK)
        c.drawString(140, y, str(value))
        y -= 22

    # QR
    qr_reader = ImageReader(BytesIO(qr_png_bytes(ticket.qr_payload)))
    c.drawImage(qr_reader, w - 240, h - 390, width=200, height=200)
    c.setFont("Helvetica", 9)
    c.setFillColor(colors.HexColor("#666666"))
    c.drawCentredString(w - 140, h - 405, "Scan at entry · valid once")

    # Footer notes
    c.setStrokeColor(colors.HexColor("#DDDDDD"))
    c.setDash(4, 4)
    c.line(40, y - 10, w - 40, y - 10)
    c.setDash()
    y -= 40
    c.setFont("Helvetica", 9)
    for note in [
        "• This ticket admits one person and can be scanned only once.",
        "• Do not share the QR code. Duplicate entries will be refused.",
        f"• Valid from {timezone.localtime(tt.valid_from).strftime('%d %b %Y %I:%M %p')} "
        f"until {timezone.localtime(tt.valid_until).strftime('%d %b %Y %I:%M %p')}.",
    ]:
        c.drawString(40, y, note)
        y -= 14


def render_tickets_pdf(tickets):
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle("MeroTicket E-Tickets")
    for t in tickets:
        _draw_ticket_page(c, t)
        c.showPage()
    c.save()
    return buf.getvalue()


def generate_ticket_assets(ticket):
    ticket.qr_image.save(f"ticket_{ticket.id}.png", ContentFile(qr_png_bytes(ticket.qr_payload)), save=False)
    ticket.receipt_pdf.save(f"receipt_{ticket.id}.pdf", ContentFile(render_tickets_pdf([ticket])), save=False)
    ticket.save(update_fields=["qr_image", "receipt_pdf"])


# ---------------------------------------------------------------------------
# Email & notifications
# ---------------------------------------------------------------------------
def send_mail_safe(subject, body, to, attachments=()):
    if not to:
        return False
    try:
        msg = EmailMessage(subject=subject, body=body, from_email=settings.DEFAULT_FROM_EMAIL, to=list(to))
        for name, content, mime in attachments:
            msg.attach(name, content, mime)
        msg.send(fail_silently=False)
        return True
    except Exception:
        logger.exception("Failed sending email '%s'", subject)
        return False


# ---------------------------------------------------------------------------
# "Few seats left" / "phase sold out" emails to the organizer
# ---------------------------------------------------------------------------
def seat_alert_threshold():
    return int(getattr(settings, "SEAT_ALERT_THRESHOLD", 10))


def _claim(model, pk, flag):
    """Set an alert flag once (safe if two sales cross the line at the same moment)."""
    return model.objects.filter(pk=pk, **{flag: False}).update(**{flag: True}) == 1


def check_seat_alerts(tt_ids):
    """Email the organizer when a ticket type or a price phase is down to the last few seats,
    and when a phase sells out (the next one has started by itself). Never raises."""
    try:
        alerts = _collect_seat_alerts(tt_ids)
    except Exception:
        logger.exception("Seat alert check failed for %s", tt_ids)
        return
    for user, title, message, link in alerts:
        try:
            Notification.objects.create(user=user, title=title, message=message, link=link)
        except Exception:
            logger.exception("Could not save seat alert notification")
    if not alerts:
        return

    def send():
        for user, title, message, _ in alerts:
            send_mail_safe(f"[MeroTicket] {title}", message, [user.email] if user.email else [])

    if getattr(settings, "SEAT_ALERTS_ASYNC", True):
        import threading
        threading.Thread(target=send, daemon=True).start()  # the buyer's page does not wait for SMTP
    else:
        send()


def _collect_seat_alerts(tt_ids):
    limit = seat_alert_threshold()
    out = []
    for t in TicketType.objects.filter(pk__in=tt_ids).select_related("event__organizer__user"):
        organizer = t.event.organizer
        if organizer is None or organizer.user is None:
            continue
        user, event = organizer.user, t.event
        link = reverse("organizer_event_edit", args=[event.pk])
        edit_hint = f"To sell more, open the event in your organizer dashboard: {settings.SITE_URL.rstrip('/')}{link}" \
            if getattr(settings, "SITE_URL", "") else "To sell more, edit the event in your organizer dashboard."

        rows = t.phase_rows
        for n, pp in enumerate(rows):
            if pp.quantity is None:
                continue
            nxt = rows[n + 1] if n + 1 < len(rows) else None
            if pp.is_sold_out and _claim(PhasePrice, pp.pk, "soldout_alert_sent"):
                PhasePrice.objects.filter(pk=pp.pk).update(low_alert_sent=True)
                if nxt:
                    then = (f"{nxt.phase.name} is now on sale at Rs {nxt.price:,.0f}"
                            + (f" ({nxt.seats_left} seats)." if nxt.seats_left is not None else "."))
                else:
                    then = (f"This was the last price phase, so '{t.name}' is now SOLD OUT"
                            + (f" although {t.limit} seats are still unassigned." if t.limit else "."))
                out.append((user, f"{pp.phase.name} sold out: {t.name} - {event.name}",
                            f"All {pp.quantity} {pp.phase.name} seats for '{t.name}' at {event.name} are sold.\n\n"
                            f"{then}\n\nWant to sell more at the {pp.phase.name} price? Add seats to "
                            f"{pp.phase.name} in the Price phases table.\n{edit_hint}", link))
            elif not pp.is_sold_out and pp.seats_left <= limit and pp is t.active_phase_price \
                    and _claim(PhasePrice, pp.pk, "low_alert_sent"):
                then = (f"When they are gone, {nxt.phase.name} starts automatically at Rs {nxt.price:,.0f}."
                        if nxt else f"This is the last price phase - when they are gone, '{t.name}' is sold out.")
                out.append((user, f"Only {pp.seats_left} {pp.phase.name} seats left: {t.name} - {event.name}",
                            f"Only {pp.seats_left} of {pp.quantity} {pp.phase.name} seats for '{t.name}' at "
                            f"{event.name} are left (Rs {pp.price:,.0f}).\n\n{then}\n\n"
                            f"Want to sell more at this price? Add seats to {pp.phase.name} in the Price phases "
                            f"table.\n{edit_hint}", link))

        if t.limit <= limit and _claim(TicketType, t.pk, "low_alert_sent"):
            title = (f"{t.name} SOLD OUT - {event.name}" if t.limit == 0
                     else f"Only {t.limit} seats left: {t.name} - {event.name}")
            out.append((user, title,
                        (f"'{t.name}' at {event.name} is sold out." if t.limit == 0 else
                         f"Only {t.limit} '{t.name}' seats are left for {event.name} (seats in unpaid "
                         f"checkouts are held for 30 minutes).")
                        + f"\n\nTo sell more, raise 'Seats available' for {t.name}.\n{edit_hint}", link))
    return out


def reset_seat_alerts(ticket_types):
    """After the organizer adds seats: allow the alerts to fire again."""
    limit = seat_alert_threshold()
    for t in ticket_types:
        if t.pk and t.limit > limit and t.low_alert_sent:
            TicketType.objects.filter(pk=t.pk).update(low_alert_sent=False)
        for pp in PhasePrice.objects.filter(ticket_type_id=t.pk):
            fields = {}
            if pp.soldout_alert_sent and not pp.is_sold_out:
                fields["soldout_alert_sent"] = False
            if pp.low_alert_sent and (pp.seats_left is None or pp.seats_left > limit):
                fields["low_alert_sent"] = False
            if fields:
                PhasePrice.objects.filter(pk=pp.pk).update(**fields)


def send_tickets_email(order, tickets):
    if not tickets or not order.email:
        return False
    events = ", ".join(e.name for e in order.events)
    body = (
        f"Hello {order.name},\n\n"
        f"Your payment was successful and your booking is confirmed.\n\n"
        f"Order: {order.purchase_order_id}\nEvent(s): {events}\nTickets: {len(tickets)}\n"
        f"Total paid: Rs. {order.amount_due:,.0f}\n\n"
        f"Your e-tickets are attached as a PDF. Please show the QR code at the entrance.\n\n"
        f"Thank you for booking with MeroTicket!"
    )
    html = _tickets_email_html(order, tickets, events)
    pdf = render_tickets_pdf(tickets)
    try:
        msg = EmailMultiAlternatives(subject=f"🎟 Your tickets – {events}", body=body,
                                     from_email=settings.DEFAULT_FROM_EMAIL, to=[order.email])
        msg.attach_alternative(html, "text/html")
        logo = _brand_bytes(LOGO_EMAIL_PNG)
        if logo:  # embedded (cid:) so mail apps show it without "load images?" prompts
            img = MIMEImage(logo, _subtype="png")
            img.add_header("Content-ID", "<meroticket-logo>")
            img.add_header("Content-Disposition", "inline", filename="meroticket-logo.png")
            msg.attach(img)
        msg.attach(f"tickets-{order.purchase_order_id}.pdf", pdf, "application/pdf")
        msg.send(fail_silently=False)
        return True
    except Exception:
        logger.exception("Failed sending tickets email for %s", order.purchase_order_id)
        return False


def _tickets_email_html(order, tickets, events):
    """Branded HTML version of the tickets email (plain text stays as the fallback)."""
    rows = [("Order", order.purchase_order_id), ("Event(s)", events), ("Tickets", str(len(tickets))),
            ("Total paid", f"Rs. {order.amount_due:,.0f}")]
    detail_rows = "".join(
        f'<tr><td style="padding:6px 0;color:#6b7280;width:110px">{escape(k)}</td>'
        f'<td style="padding:6px 0;color:#141414;font-weight:600">{escape(v)}</td></tr>' for k, v in rows)
    logo = ('<img src="cid:meroticket-logo" width="180" height="86" alt="MeroTicket" style="display:block;border:0">'
            if _brand_bytes(LOGO_EMAIL_PNG) else
            '<span style="font:800 24px Arial,sans-serif;color:#FFC20E">MERO TICKET</span>')
    return f"""<!doctype html><html><body style="margin:0;padding:0;background:#f3f4f6">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f4f6;padding:24px 12px">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border-radius:10px;overflow:hidden;font-family:Arial,Helvetica,sans-serif">
  <tr><td style="background:#141414;padding:20px 24px">{logo}</td></tr>
  <tr><td style="height:5px;background:#FFC20E;font-size:0;line-height:0">&nbsp;</td></tr>
  <tr><td style="padding:26px 24px 8px;color:#141414">
    <h1 style="margin:0 0 10px;font-size:20px">Booking confirmed 🎉</h1>
    <p style="margin:0 0 16px;font-size:15px;line-height:1.5">Hello {escape(order.name)},<br>
    Your payment was successful and your booking is confirmed.</p>
    <table role="presentation" cellpadding="0" cellspacing="0" style="font-size:14px;width:100%;border-top:1px solid #e5e7eb;border-bottom:1px solid #e5e7eb;margin-bottom:16px">{detail_rows}</table>
    <p style="margin:0 0 8px;font-size:14px;line-height:1.5">Your e-tickets are attached as a PDF.
    <strong>Please show the QR code at the entrance.</strong></p>
  </td></tr>
  <tr><td style="padding:16px 24px 24px;color:#6b7280;font-size:12px">Thank you for booking with MeroTicket!</td></tr>
</table></td></tr></table></body></html>"""


def notify(user, title, message, link="", email=False):
    if not user:
        return None
    n = Notification.objects.create(user=user, title=title, message=message, link=link)
    profile = getattr(user, "profile", None)
    if email and user.email and (profile is None or profile.email_notifications):
        send_mail_safe(title, message, [user.email])
    return n


def event_ticket_holders(event):
    """Distinct (user, email, name) for paid ticket holders of an event."""
    seen, holders = set(), []
    qs = Ticket.objects.filter(ticket_type__event=event, payment_status="PAID").select_related("user")
    for t in qs:
        key = t.user_id or t.purchaser_email.lower()
        if key in seen:
            continue
        seen.add(key)
        holders.append((t.user, t.purchaser_email, t.purchaser_name))
    return holders


def broadcast_to_attendees(event, title, message):
    count = 0
    for user, email, _ in event_ticket_holders(event):
        if user:
            notify(user, title, message, link=event.get_absolute_url())
        if email:
            send_mail_safe(title, message, [email])
        count += 1
    return count


# ---------------------------------------------------------------------------
# Postponed / moved events
# ---------------------------------------------------------------------------
def reschedule_event(event, *, old_date, old_end=None, old_location="", old_city="", validity_before=None,
                     offer_refunds=False, message=""):
    """Call after an event's date/time or venue was changed and saved.
    - shifts each ticket type's entry window by the same amount as the start date, unless the organizer
      edited that window in the same save (validity_before = {tt_id: (valid_from, valid_until)} before saving)
    - remembers the original date, optionally opens a refund window until the new start
    - tells every ticket holder (email + notification). Returns the number of holders told."""
    from .models import TicketType
    date_moved = old_date != event.date
    venue_moved = (old_location or "") != (event.location or "") or (old_city or "") != (event.city or "")
    if not (date_moved or venue_moved):
        return 0
    fields = []
    if date_moved:
        minute = lambda d: d.replace(second=0, microsecond=0) if d else d  # noqa: E731 - form inputs drop seconds
        delta = minute(event.date) - minute(old_date)
        for tt in TicketType.objects.filter(event=event):
            before = (validity_before or {}).get(tt.pk)
            if before is None or tuple(map(minute, before)) == (minute(tt.valid_from), minute(tt.valid_until)):
                tt.valid_from = tt.valid_from + delta if tt.valid_from else tt.valid_from
                tt.valid_until = tt.valid_until + delta if tt.valid_until else tt.valid_until
                tt.save(update_fields=["valid_from", "valid_until"])
        if not event.rescheduled_from:
            event.rescheduled_from = old_date
            fields.append("rescheduled_from")
        if event.date - timezone.now() > timedelta(hours=24):
            event.reminder_sent = False  # remind again before the new date
            fields.append("reminder_sent")
    if offer_refunds:
        event.refund_override_until = event.date
        fields.append("refund_override_until")
    if fields:
        event.save(update_fields=fields)

    when = timezone.localtime(event.date).strftime("%A, %d %B %Y at %I:%M %p")
    was = timezone.localtime(old_date).strftime("%d %B %Y, %I:%M %p")
    lines = [f"Important update for '{event.name}'."]
    if date_moved:
        lines.append(f"New date: {when} (was {was}).")
    if venue_moved:
        lines.append(f"New venue: {', '.join(v for v in (event.location, event.city) if v) or 'to be announced'}.")
    lines.append("Your tickets stay valid for the new date and venue - no action needed.")
    if offer_refunds:
        lines.append("If you can no longer attend, you can request a refund from your booking until the event starts.")
    if message.strip():
        lines.append(message.strip())
    title = f"{'Rescheduled' if date_moved else 'Venue changed'}: {event.name}"
    return broadcast_to_attendees(event, title, "\n".join(lines))


# ---------------------------------------------------------------------------
# Ticket transfers
# ---------------------------------------------------------------------------
def transfer_ticket(ticket, *, from_user, to_email):
    """Send one ticket to another MeroTicket account. The QR code is replaced, so only the
    new holder's copy works at the gate. Raises OrderError with a readable reason."""
    from django.contrib.auth.models import User
    from .models import TicketTransfer
    event = ticket.ticket_type.event
    holder_id = ticket.user_id or (ticket.order.user_id if ticket.order_id else None)
    if holder_id != from_user.pk:
        raise OrderError("You can only transfer your own tickets.")
    if not event.allow_transfers:
        raise OrderError("The organizer does not allow ticket transfers for this event.")
    if ticket.source != Ticket.SOURCE_ONLINE or ticket.payment_status != "PAID" or ticket.status != "VALID":
        raise OrderError("Only valid, unused tickets can be transferred.")
    if event.is_past or event.status == event.STATUS_CANCELLED:
        raise OrderError("Tickets for an ended or cancelled event cannot be transferred.")
    if ticket.order_id and ticket.order.refund_requests.filter(status="pending").exists():
        raise OrderError("This booking has an open refund request.")
    to = User.objects.filter(email__iexact=(to_email or "").strip(), is_active=True).first()
    if not to:
        raise OrderError("No MeroTicket account uses that email. Ask the person to sign up first.")
    if to.pk == from_user.pk:
        raise OrderError("That is your own account.")
    with transaction.atomic():
        t = Ticket.objects.select_for_update().get(pk=ticket.pk)
        if t.status != "VALID":
            raise OrderError("Only valid, unused tickets can be transferred.")
        t.user = to
        t.transferred_from = from_user
        t.transferred_at = timezone.now()
        t.purchaser_name = to.get_full_name() or to.username
        t.purchaser_email = to.email
        t.purchaser_phone = getattr(getattr(to, "profile", None), "phone", "") or ""
        t.qr_token = secrets.token_urlsafe(32)  # old QR stops working
        t.qr_image = ""
        t.save()
        TicketTransfer.objects.create(ticket=t, from_user=from_user, to_user=to)
    from django.urls import reverse
    notify(to, f"You received a ticket: {event.name}",
           f"{from_user.get_full_name() or from_user.email} sent you a {t.ticket_type.name} ticket for {event.name} "
           f"on {timezone.localtime(event.date):%d %b %Y, %I:%M %p}. Find it under My tickets.",
           link=reverse("my_tickets"), email=True)
    notify(from_user, "Ticket transferred",
           f"Your {t.ticket_type.name} ticket for {event.name} was sent to {to.email}. Your copy no longer works.",
           link=t.order.get_absolute_url() if t.order_id else "")
    return t


# ---------------------------------------------------------------------------
# Refunds & cancellations
# ---------------------------------------------------------------------------
def create_refund_request(order, event, user, *, reason, payout_method, account_name, account_number, bank_name=""):
    """Customer asks for a refund of ONE event's tickets in an order (checked against the refund rules)."""
    from .models import RefundRequest
    opt = order.refund_option_for(event.pk)
    if not opt or not opt["allowed"]:
        raise OrderError((opt or {}).get("message") or "A refund cannot be requested for these tickets.")
    r = RefundRequest.objects.create(
        order=order, event=event, user=user, reason=reason, amount=opt["amount"], tickets_count=opt["tickets"],
        payout_method=payout_method, account_name=account_name.strip(), account_number=account_number.strip(),
        bank_name=bank_name.strip())
    notify(user, "Refund requested",
           f"We received your refund request for {event.name} (order {order.purchase_order_id}, "
           f"Rs. {r.amount:,.2f}). We'll review it and email you the decision.", link=order.get_absolute_url())
    return r


def _refund_tickets(refund):
    """Tickets a refund covers: that event's paid tickets in the order (old requests: the whole order)."""
    qs = refund.order.tickets.filter(payment_status="PAID")
    return qs.filter(ticket_type__event_id=refund.event_id) if refund.event_id else qs


def approve_refund(refund, note="", amount=None):
    """Approve: cancel ONLY the tickets this refund covers, put the seats back on sale, and record the
    amount owed. The money is then paid outside the system and recorded with mark_refund_paid()."""
    from .models import RefundRequest
    with transaction.atomic():
        order = PaymentOrder.objects.select_for_update().get(pk=refund.order_id)
        refund = RefundRequest.objects.select_for_update().get(pk=refund.pk)
        if refund.status != RefundRequest.STATUS_PENDING:
            return refund
        tickets = _refund_tickets(refund)
        restock = {}
        for t in tickets.filter(status="VALID"):
            restock[t.ticket_type_id] = restock.get(t.ticket_type_id, 0) + 1
        tickets.update(status="CANCELLED", payment_status="REFUNDED")
        for tt_id, n in restock.items():
            TicketType.objects.filter(pk=tt_id).update(limit=F("limit") + n, sold=F("sold") - n)
        if not order.tickets.filter(payment_status="PAID").exists():
            order.status = PaymentOrder.STATUS_REFUNDED
            order.save(update_fields=["status"])
        if not refund.amount:
            refund.amount = order.amount_due
        approved = Decimal(amount) if amount not in (None, "") else refund.amount
        refund.approved_amount = max(Decimal("0"), min(approved, refund.amount))
        refund.status = RefundRequest.STATUS_APPROVED
        refund.processed_at = timezone.now()
        if note:
            refund.admin_note = note
        refund.save()
    where = refund.get_payout_method_display() or "your account"
    notify(refund.user or order.user, "Refund approved",
           f"Your refund for {refund.event.name if refund.event else 'order ' + order.purchase_order_id} was approved. "
           f"Rs. {refund.approved_amount:,.2f} will be sent to your {where} ({refund.account_number or '-'}) "
           f"within 7 working days." + (f" Note: {refund.admin_note}" if refund.admin_note else ""),
           link=order.get_absolute_url(), email=True)
    return refund


def mark_refund_paid(refund, *, user=None, amount=None, method="", reference="", paid_at=None):
    """Record that an approved refund was paid out (bank / wallet transfer or cash, outside the system)."""
    from .models import RefundRequest
    if refund.status != RefundRequest.STATUS_APPROVED:
        raise OrderError("Only approved refunds can be marked as paid.")
    refund.paid_amount = Decimal(amount) if amount not in (None, "") else refund.approved_amount
    refund.paid_method = method or refund.payout_method
    refund.paid_reference = (reference or "").strip()
    refund.paid_at = paid_at or timezone.now()
    refund.paid_by = user
    refund.status = RefundRequest.STATUS_PAID
    refund.save()
    notify(refund.user or refund.order.user, "Refund sent",
           f"Rs. {refund.paid_amount:,.2f} for {refund.event.name if refund.event else 'your booking'} was sent by "
           f"{refund.get_paid_method_display() or 'transfer'}"
           + (f" (reference {refund.paid_reference})" if refund.paid_reference else "") + ".",
           link=refund.order.get_absolute_url(), email=True)
    return refund


def refund_totals(qs):
    """{pending, owed, paid, rejected} -> {"n", "amount"} for a RefundRequest queryset."""
    from django.db.models import Count, Q, Sum
    a = qs.aggregate(
        pending_n=Count("id", filter=Q(status="pending")), pending=Sum("amount", filter=Q(status="pending")),
        owed_n=Count("id", filter=Q(status="approved")), owed=Sum("approved_amount", filter=Q(status="approved")),
        paid_n=Count("id", filter=Q(status="paid")), paid=Sum("paid_amount", filter=Q(status="paid")),
        rejected_n=Count("id", filter=Q(status="rejected")))
    z = lambda v: v or Decimal("0")  # noqa: E731
    return {"pending": {"n": a["pending_n"], "amount": z(a["pending"])},
            "owed": {"n": a["owed_n"], "amount": z(a["owed"])},
            "paid": {"n": a["paid_n"], "amount": z(a["paid"])},
            "rejected": {"n": a["rejected_n"]}}


def event_refunds(event):
    """Refund requests that belong to an event (incl. old whole-order requests of its orders)."""
    from django.db.models import Q
    from .models import RefundRequest
    return RefundRequest.objects.filter(
        Q(event=event) | Q(event__isnull=True, order__tickets__ticket_type__event=event)).distinct()


def reject_refund(refund, note=""):
    from .models import RefundRequest
    refund.status = RefundRequest.STATUS_REJECTED
    refund.processed_at = timezone.now()
    refund.admin_note = note or refund.admin_note
    refund.save()
    notify(refund.user or refund.order.user, "Refund request rejected",
           f"Your refund request for order {refund.order.purchase_order_id} was rejected. {refund.admin_note}",
           link=refund.order.get_absolute_url(), email=True)


def cancel_event(event, reason=""):
    from .models import Event
    event.status = Event.STATUS_CANCELLED
    event.save(update_fields=["status"])
    Ticket.objects.filter(ticket_type__event=event, status="VALID").update(status="CANCELLED")
    msg = (f"We're sorry – '{event.name}' scheduled for "
           f"{timezone.localtime(event.date).strftime('%d %b %Y')} has been cancelled. {reason}\n"
           f"You can request a refund from your bookings page.")
    return broadcast_to_attendees(event, f"Event cancelled: {event.name}", msg)


def retry_issue(order):
    """Admin action: issue tickets for an order whose payment was confirmed but issuing failed."""
    if order.is_verified:
        return "Tickets were already issued."
    log = order.payment_logs.filter(event="confirmed").order_by("-created_at").first()
    if not log:
        return "No confirmed payment on record - use 'Check with gateway' first."
    result, tickets = finalize_order(order.pk, log.reference, log.payload, payment_method=log.gateway)
    if result == "ok":
        return f"Issued {len(tickets)} ticket(s) and emailed the customer."
    if result == "already":
        return "Tickets were already issued."
    return "Still failing - check the server log."


# ---------------------------------------------------------------------------
# Offline QR tickets (super admin only): printed tickets that are scanned like paid ones.
# They use up seats, are stored with payment_status="OFFLINE" / source="offline", and their
# value is reported separately from online revenue.
# ---------------------------------------------------------------------------
MAX_OFFLINE_BATCH = 1000


def generate_offline_batch(*, ticket_type, quantity, unit_value=None, note="", user=None):
    """Create `quantity` offline QR tickets for a ticket type. Raises OrderError."""
    quantity = int(quantity)
    if not 1 <= quantity <= MAX_OFFLINE_BATCH:
        raise OrderError(f"Quantity must be between 1 and {MAX_OFFLINE_BATCH}.")
    if unit_value is None:
        unit_value = ticket_type.price
    unit_value = Decimal(unit_value)
    if unit_value < 0:
        raise OrderError("Value per ticket cannot be negative.")
    with transaction.atomic():
        tt = TicketType.objects.select_for_update().select_related("event").get(pk=ticket_type.pk)
        if tt.event.status == "cancelled":
            raise OrderError(f"'{tt.event.name}' is cancelled.")
        if not tt.event.is_published or tt.event.is_past:
            raise OrderError(f"'{tt.event.name}' is not an active event (not published, or already over).")
        if tt.limit < quantity:
            raise OrderError(f"Only {tt.limit} '{tt.name}' seats are left for {tt.event.name}. "
                             f"Generate fewer QR codes or increase the ticket quantity first.")
        TicketType.objects.filter(pk=tt.pk).update(limit=F("limit") - quantity,
                                                    offline_issued=F("offline_issued") + quantity)
        batch = OfflineBatch.objects.create(event=tt.event, ticket_type=tt, quantity=quantity,
                                            unit_value=unit_value, note=note[:200], created_by=user)
        numbers = TicketCounter.reserve(quantity)
        Ticket.objects.bulk_create([
            Ticket(ticket_type=tt, ticket_number=num, qr_token=secrets.token_urlsafe(32), price_paid=unit_value,
                   purchaser_name="Offline ticket", purchaser_email="", purchaser_phone="",
                   payment_status="OFFLINE", source=Ticket.SOURCE_OFFLINE, offline_batch=batch, status="VALID")
            for num in numbers
        ])
    logger.info("Offline QR batch #%s: %s x %s by %s", batch.pk, quantity, tt, user)
    return batch


def void_offline_batch(batch, user=None):
    """Cancel the batch's unused QR codes (used ones stay used) and give their seats back."""
    with transaction.atomic():
        b = OfflineBatch.objects.select_for_update().get(pk=batch.pk)
        if b.voided_at:
            return 0
        unused = Ticket.objects.filter(offline_batch=b, status="VALID")
        n = unused.update(status="CANCELLED")
        if n:
            TicketType.objects.filter(pk=b.ticket_type_id).update(limit=F("limit") + n,
                                                                  offline_issued=F("offline_issued") - n)
        b.voided_at = timezone.now()
        b.save(update_fields=["voided_at"])
    logger.info("Offline QR batch #%s voided by %s: %s unused codes cancelled", batch.pk, user, n)
    return n


def offline_summary(tickets):
    """Counts and value for a queryset of tickets, offline only, excluding voided codes."""
    from django.db.models import Count, Q, Sum
    qs = tickets.filter(source=Ticket.SOURCE_OFFLINE).exclude(status="CANCELLED")
    agg = qs.aggregate(n=Count("id"), value=Sum("price_paid"), scanned=Count("id", filter=Q(status="USED")))
    return {"n": agg["n"] or 0, "value": agg["value"] or Decimal("0"), "scanned": agg["scanned"] or 0}


def event_settlement(event):
    """Final numbers for one event: online sales, refunds, commission, payout, attendance and offline QR,
    overall and per ticket type. JSON-safe (money as strings) so it can be frozen on completion."""
    from django.db.models import Count, Q, Sum
    m = lambda v: str(Decimal(v or 0).quantize(Decimal("0.01")))  # noqa: E731
    online_qs = sold_tickets().filter(ticket_type__event=event)
    refunded_qs = Ticket.objects.filter(ticket_type__event=event, payment_status="REFUNDED", source=Ticket.SOURCE_ONLINE)
    offline_qs = Ticket.objects.filter(ticket_type__event=event, source=Ticket.SOURCE_OFFLINE)
    active = ~Q(status="CANCELLED")

    def online_block(qs):
        t = money_totals(qs)
        checked_in = qs.filter(status="USED").count()
        return {"tickets": t["tickets"], "gross": m(t["gross"]), "discount": m(t["discount"]),
                "platform_discount": m(t["platform_discount"]), "organizer_discount": m(t["organizer_discount"]),
                "paid": m(t["paid"]), "commission": m(t["commission"]), "income": m(t["income"]),
                "payout": m(t["payout"]), "checked_in": checked_in, "no_show": t["tickets"] - checked_in}

    def offline_block(qs):
        a = qs.aggregate(generated=Count("id"), voided=Count("id", filter=Q(status="CANCELLED")),
                         active=Count("id", filter=active), scanned=Count("id", filter=Q(status="USED")),
                         value=Sum("price_paid", filter=active), scanned_value=Sum("price_paid", filter=Q(status="USED")))
        value, scanned_value = Decimal(a["value"] or 0), Decimal(a["scanned_value"] or 0)
        return {"generated": a["generated"], "voided": a["voided"], "active": a["active"], "scanned": a["scanned"],
                "expired": a["active"] - a["scanned"], "value": m(value), "scanned_value": m(scanned_value),
                "expired_value": m(value - scanned_value)}

    refunded = refunded_qs.aggregate(n=Count("id"), gross=Sum("price_paid"), discount=Sum("discount_amount"))
    online, offline = online_block(online_qs), offline_block(offline_qs)
    offline["batches"] = OfflineBatch.objects.filter(event=event).count()
    types = []
    for tt in event.ticket_types.order_by("price", "name"):
        types.append({"name": tt.name, "price": m(tt.price),
                      "online": online_block(online_qs.filter(ticket_type=tt)),
                      "offline": offline_block(offline_qs.filter(ticket_type=tt))})
    admitted = online["checked_in"] + offline["scanned"]
    valid = online["tickets"] + offline["active"]
    return {
        "computed_at": timezone.now().isoformat(),
        "computed_label": timezone.localtime().strftime("%d %b %Y, %I:%M %p"),
        "event": {"name": event.name, "date": timezone.localtime(event.date).isoformat(),
                  "organizer": event.organizer.company_name if event.organizer else "",
                  "status": event.get_status_display(), "commission_rate": str(event.effective_commission)},
        "online": online,
        "refunded": {"tickets": refunded["n"],
                     "amount": m(Decimal(refunded["gross"] or 0) - Decimal(refunded["discount"] or 0))},
        "refunds": {k: {"n": v["n"], **({"amount": m(v["amount"])} if "amount" in v else {})}
                    for k, v in refund_totals(event_refunds(event)).items()},
        "offline": offline,
        "attendance": {"valid": valid, "admitted": admitted, "no_show": valid - admitted,
                       "rate": round(admitted * 100 / valid, 1) if valid else 0},
        "types": types,
    }


def complete_event(event, user=None, payout_reference="", note=""):
    """Freeze the event's final numbers and record the payout; tells the organizer."""
    from django.urls import reverse
    if not event.can_complete:
        raise OrderError("This event cannot be completed yet (it must be over, and not already completed).")
    open_refunds = refund_totals(event_refunds(event))
    if open_refunds["pending"]["n"] or open_refunds["owed"]["n"]:
        raise OrderError(f"{event.name} has {open_refunds['pending']['n']} pending and {open_refunds['owed']['n']} "
                         f"approved-but-unpaid refund(s). Decide and pay them first, so the settlement matches.")
    event.settlement = event_settlement(event)
    event.completed_at = timezone.now()
    event.completed_by = user
    event.payout_reference = payout_reference.strip()
    event.settlement_note = note.strip()
    event.save(update_fields=["settlement", "completed_at", "completed_by", "payout_reference", "settlement_note"])
    if event.organizer:
        s = event.settlement
        notify(event.organizer.user, f"Settlement completed: {event.name}",
               f"Final numbers for {event.name} are locked. Online payout: Rs {Decimal(s['online']['payout']):,.2f}"
               + (f" (reference {event.payout_reference})" if event.payout_reference else "") + ".",
               link=reverse("organizer_settlement", args=[event.pk]), email=True)
    return event


def reopen_event(event):
    """Undo a completion (e.g. to approve a late refund); the snapshot is recomputed on the next completion."""
    event.completed_at = None
    event.completed_by = None
    event.settlement = None
    event.save(update_fields=["completed_at", "completed_by", "settlement"])
    return event


# ---------------------------------------------------------------------------
# Stored-file cleanup for settled events
# Ticket PDFs for customers are rendered on the fly, so the per-ticket QR image / receipt PDF saved at
# purchase and the offline ticket designs are not needed once an event is completed. Numbers stay.
# ---------------------------------------------------------------------------
def _event_files(event):
    """[(owner, field_name, file)] of deletable stored files for an event."""
    from .models import TicketDesign
    files = []
    for t in Ticket.objects.filter(ticket_type__event=event).exclude(qr_image="", receipt_pdf="").only(
            "id", "qr_image", "receipt_pdf"):
        if t.qr_image:
            files.append((t, "qr_image", t.qr_image))
        if t.receipt_pdf:
            files.append((t, "receipt_pdf", t.receipt_pdf))
    for d in TicketDesign.objects.filter(event=event):
        files.append((d, "image", d.image))
    return files


def _file_size(f):
    try:
        return f.storage.size(f.name)
    except Exception:  # noqa: BLE001 - already missing on disk
        return 0


def event_file_usage(event):
    """Counts and total size of the event's deletable stored files."""
    usage = {"qr": 0, "receipts": 0, "designs": 0, "bytes": 0}
    key = {"qr_image": "qr", "receipt_pdf": "receipts", "image": "designs"}
    for _, field, f in _event_files(event):
        usage[key[field]] += 1
        usage["bytes"] += _file_size(f)
    usage["files"] = usage["qr"] + usage["receipts"] + usage["designs"]
    return usage


def cleanup_event_files(event):
    """Delete the stored QR images, receipt PDFs and ticket designs of a COMPLETED event.
    Tickets, scans, money and the frozen settlement are kept. Returns what was removed."""
    from .models import TicketDesign
    if not event.is_completed:
        raise OrderError("Only completed (settled) events can have their files cleaned up.")
    usage = event_file_usage(event)
    for owner, field, f in _event_files(event):
        try:
            f.storage.delete(f.name)
        except Exception:  # noqa: BLE001
            logger.warning("Cleanup: could not delete %s", f.name)
        if isinstance(owner, Ticket):
            setattr(owner, field, "")
            owner.save(update_fields=[field])
    TicketDesign.objects.filter(event=event).delete()  # batches keep working (design -> NULL = plain QR)
    event.files_cleaned_at = timezone.now()
    event.save(update_fields=["files_cleaned_at"])
    return usage


# ---------------------------------------------------------------------------
# Deleting an event (organizer). Only events that never had an order: anything with a payment
# attempt, a ticket or an offline batch must be cancelled / hidden instead, so tickets, money
# records, settlements and reports are never lost.
# ---------------------------------------------------------------------------
def events_with_history(event_ids):
    """The ids (of `event_ids`) that have any order, ticket or offline QR batch."""
    from .models import OfflineBatch
    ids = set(event_ids)
    if not ids:
        return set()
    found = set(PaymentOrder.objects.filter(items__ticket_type__event_id__in=ids)
                .values_list("items__ticket_type__event_id", flat=True))
    found |= set(PaymentOrder.objects.filter(ticket_type__event_id__in=ids).values_list("ticket_type__event_id", flat=True))
    found |= set(Ticket.objects.filter(ticket_type__event_id__in=ids).values_list("ticket_type__event_id", flat=True))
    found |= set(OfflineBatch.objects.filter(event_id__in=ids).values_list("event_id", flat=True))
    return found & ids


def event_delete_blockers(event):
    """Why this event cannot be deleted ([] = it can)."""
    from .models import OfflineBatch
    reasons = []
    orders = PaymentOrder.objects.filter(Q(items__ticket_type__event=event) | Q(ticket_type__event=event)).distinct()
    if orders.exists():
        reasons.append(f"{orders.count()} order(s) were placed for it (including unpaid or abandoned checkouts).")
    tickets = Ticket.objects.filter(ticket_type__event=event)
    if tickets.exists():
        reasons.append(f"{tickets.count()} ticket(s) were issued for it.")
    if OfflineBatch.objects.filter(event=event).exists():
        reasons.append("Offline QR tickets were generated for it.")
    return reasons


def delete_event(event):
    """Permanently delete an event that has no history, with its images and design files.
    Raises OrderError when it has orders/tickets (checked again under a row lock)."""
    from .models import Event, EventImage, TicketDesign
    with transaction.atomic():
        event = Event.objects.select_for_update().get(pk=event.pk)
        reasons = event_delete_blockers(event)
        if reasons:
            raise OrderError("This event cannot be deleted: " + " ".join(reasons))
        files = [event.image] + [i.image for i in EventImage.objects.filter(event=event)] + \
                [d.image for d in TicketDesign.objects.filter(event=event)]
        name = event.name
        event.delete()   # cascades: ticket types, price phases, images, designs, coupons, wishlist, reviews
    for f in files:      # after the commit: a failed delete must not leave orphan rows pointing at missing files
        if f and f.name:
            try:
                f.storage.delete(f.name)
            except Exception:  # noqa: BLE001
                logger.warning("Delete event %s: could not delete file %s", name, f.name)
    logger.info("Event deleted by organizer: %s", name)
    return name


# ---------------------------------------------------------------------------
# End-of-event report: sales vs attendance, check-in timeline, channels, gate, reviews
# ---------------------------------------------------------------------------
def event_report(event):
    from datetime import timedelta as _td
    from django.db.models import Avg, Count, Q, Sum
    from django.db.models.functions import TruncDate
    from .models import Review, ScanLog
    tz_local = timezone.localtime
    s = event_settlement(event)

    # Per ticket type: sold vs admitted
    types = []
    for t in s["types"]:
        valid = t["online"]["tickets"] + t["offline"]["active"]
        admitted = t["online"]["checked_in"] + t["offline"]["scanned"]
        types.append({"name": t["name"], "online": t["online"]["tickets"], "offline": t["offline"]["active"],
                      "valid": valid, "admitted": admitted, "no_show": valid - admitted,
                      "rate": round(admitted * 100 / valid, 1) if valid else 0})

    # Check-in timeline (bucket size adapts to how long the gates were open)
    used = list(Ticket.objects.filter(ticket_type__event=event, status="USED", used_time__isnull=False)
                .values_list("used_time", flat=True).order_by("used_time"))
    timeline = {"labels": [], "counts": [], "first": None, "last": None, "peak": None, "bucket": 0}
    if used:
        first, last = tz_local(used[0]), tz_local(used[-1])
        span = (last - first).total_seconds() / 3600
        step = 15 if span <= 6 else 30 if span <= 12 else 60 if span <= 48 else 24 * 60
        start = first.replace(minute=(first.minute // min(step, 60)) * min(step, 60) if step < 24 * 60 else 0,
                              second=0, microsecond=0)
        if step == 24 * 60:
            start = start.replace(hour=0)
        n = int((last - start).total_seconds() // (step * 60)) + 1
        counts = [0] * n
        for u in used:
            counts[int((tz_local(u) - start).total_seconds() // (step * 60))] += 1
        fmt = "%d %b" if step == 24 * 60 else ("%I:%M %p" if span <= 20 else "%d %b %I:%M %p")
        labels = [(start + _td(minutes=step * i)).strftime(fmt).lstrip("0") for i in range(n)]
        peak = max(range(n), key=lambda i: counts[i])
        timeline = {"labels": labels, "counts": counts, "bucket": step,
                    "first": first.strftime("%d %b %Y, %I:%M %p"), "last": last.strftime("%d %b %Y, %I:%M %p"),
                    "peak": {"label": labels[peak], "count": counts[peak]}}

    # Sales per day: online (payment date) and offline (generated date)
    online_qs = sold_tickets().filter(ticket_type__event=event)
    daily = {}
    for r in online_qs.annotate(day=TruncDate("order__verified_at")).values("day").annotate(n=Count("id")):
        if r["day"]:
            daily.setdefault(r["day"], [0, 0])[0] = r["n"]
    for r in (Ticket.objects.filter(ticket_type__event=event, source=Ticket.SOURCE_OFFLINE).exclude(status="CANCELLED")
              .annotate(day=TruncDate("created_at")).values("day").annotate(n=Count("id"))):
        daily.setdefault(r["day"], [0, 0])[1] = r["n"]
    days = sorted(daily)
    sales = {"labels": [d.strftime("%d %b") for d in days], "online": [daily[d][0] for d in days],
             "offline": [daily[d][1] for d in days]}
    if days:
        best = max(days, key=lambda d: sum(daily[d]))
        sales["best"] = {"label": best.strftime("%d %b %Y"), "count": sum(daily[best])}
        event_day = tz_local(event.date).date()
        before = [d for d in days if d < event_day]
        sales["first_sale"] = days[0].strftime("%d %b %Y")
        sales["days_before_first"] = (event_day - days[0]).days if before else 0

    # Payment methods and coupons (online)
    methods = [{"method": dict(PaymentOrder._meta.get_field("payment_method").choices).get(r["order__payment_method"])
                or (r["order__payment_method"] or "Other"), "tickets": r["n"], "paid": r["paid"] or 0}
               for r in online_qs.values("order__payment_method")
               .annotate(n=Count("id"), paid=Sum("price_paid") - Sum("discount_amount")).order_by("-n")]
    coupons = [{"code": r["order__coupon__code"], "tickets": r["n"], "discount": r["discount"] or 0}
               for r in online_qs.filter(order__coupon__isnull=False).values("order__coupon__code")
               .annotate(n=Count("id"), discount=Sum("discount_amount")).order_by("-n")]

    # Gate: scans per staff member and rejected attempts
    logs = ScanLog.objects.filter(ticket__ticket_type__event=event)
    gate = [{"staff": r["staff__username"] or "(deleted user)", "valid": r["valid"], "repeat": r["repeat"],
             "rejected": r["total"] - r["valid"] - r["repeat"], "total": r["total"]}
            for r in logs.values("staff__username").annotate(
                total=Count("id"), valid=Count("id", filter=Q(result="valid")),
                repeat=Count("id", filter=Q(result="already_used"))).order_by("-total")]
    gate_totals = {k: sum(g[k] for g in gate) for k in ("valid", "repeat", "rejected", "total")}

    reviews = Review.objects.filter(event=event, approved=True)
    agg = reviews.aggregate(avg=Avg("rating"), n=Count("id"))
    dist = {r["rating"]: r["n"] for r in reviews.values("rating").annotate(n=Count("id"))}
    return {
        "s": s, "types": types, "timeline": timeline, "sales": sales, "methods": methods, "coupons": coupons,
        "gate": gate, "gate_totals": gate_totals,
        "reviews": {"avg": round(agg["avg"], 1) if agg["avg"] else None, "n": agg["n"],
                    "dist": [{"stars": k, "n": dist.get(k, 0),
                              "pct": round(dist.get(k, 0) * 100 / agg["n"]) if agg["n"] else 0} for k in range(5, 0, -1)]},
    }


def offline_breakdown(tickets):
    """Offline QR tickets grouped per event, with a row per ticket type, for the super admin's and the
    organizer's reports. `tickets` is any Ticket queryset (e.g. scoped to one organizer or event).
    Voided codes are counted separately and never included in the value."""
    from django.db.models import Count, Q, Sum
    active = ~Q(status="CANCELLED")
    rows = (tickets.filter(source=Ticket.SOURCE_OFFLINE)
            .values("ticket_type__event_id", "ticket_type__event__name", "ticket_type__event__date",
                    "ticket_type__event__end_date", "ticket_type__event__completed_at",
                    "ticket_type__event__organizer__company_name", "ticket_type_id", "ticket_type__name")
            .annotate(generated=Count("id"), voided=Count("id", filter=Q(status="CANCELLED")),
                      active=Count("id", filter=active), scanned=Count("id", filter=Q(status="USED")),
                      value=Sum("price_paid", filter=active), scanned_value=Sum("price_paid", filter=Q(status="USED")))
            .order_by("ticket_type__event__date", "ticket_type__event__name", "ticket_type__name"))
    keys = ("generated", "voided", "active", "scanned", "unused", "value", "scanned_value", "unused_value")
    now = timezone.now()
    zero = lambda: {k: (Decimal("0") if "value" in k else 0) for k in keys}  # noqa: E731
    events, totals = {}, zero()
    batch_counts = dict(OfflineBatch.objects.filter(tickets__in=tickets).values("event_id")
                        .annotate(n=Count("id", distinct=True)).values_list("event_id", "n"))
    for r in rows:
        r["value"] = r["value"] or Decimal("0")
        r["scanned_value"] = r["scanned_value"] or Decimal("0")
        r["unused"] = r["active"] - r["scanned"]
        r["unused_value"] = r["value"] - r["scanned_value"]
        eid = r["ticket_type__event_id"]
        ev = events.setdefault(eid, {
            "id": eid, "name": r["ticket_type__event__name"], "date": r["ticket_type__event__date"],
            "organizer": r["ticket_type__event__organizer__company_name"] or "-",
            # after the event, unused codes can no longer be scanned: they are shown as "expired"
            "ended": (r["ticket_type__event__end_date"] or r["ticket_type__event__date"]) < now,
            "completed": r["ticket_type__event__completed_at"] is not None,
            "batches": batch_counts.get(eid, 0), "types": [], **zero()})
        ev["types"].append({"name": r["ticket_type__name"], **{k: r[k] for k in keys}})
        for k in keys:
            ev[k] += r[k]
            totals[k] += r[k]
    totals["batches"] = sum(e["batches"] for e in events.values())
    totals["expired"] = sum(e["unused"] for e in events.values() if e["ended"])
    return list(events.values()), totals


def offline_breakdown_csv(response, events, totals, with_organizer=True):
    """Write the breakdown as CSV rows (one line per ticket type, a subtotal per event)."""
    import csv
    w = csv.writer(response)
    head = ["Event", "Event date"] + (["Organizer"] if with_organizer else []) + [
        "Ticket type", "Generated", "Voided", "Active", "Scanned", "Unused", "Value (Rs)", "Scanned value (Rs)",
        "Unused value (Rs)", "Status"]
    w.writerow(head)
    nums = lambda d: [d["generated"], d["voided"], d["active"], d["scanned"], d["unused"],  # noqa: E731
                      d["value"], d["scanned_value"], d["unused_value"]]
    for e in events:
        base = [e["name"], timezone.localtime(e["date"]).strftime("%Y-%m-%d")] + ([e["organizer"]] if with_organizer else [])
        status = "Completed" if e["completed"] else ("Ended - unused codes expired" if e["ended"] else "Upcoming")
        for t in e["types"]:
            w.writerow(base + [t["name"]] + nums(t) + [status])
        w.writerow(base + ["EVENT TOTAL"] + nums(e) + [status])
    w.writerow(["ALL EVENTS", ""] + ([""] if with_organizer else []) + [""] + nums(totals))


def render_offline_sheet(batch):
    """Printable A4 PDF: 12 QR tickets per page (3 x 4) with dashed cut lines."""
    tickets = list(batch.tickets.exclude(status="CANCELLED").select_related("ticket_type__event")
                   .order_by("ticket_number"))
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle(f"MeroTicket offline QR batch {batch.pk}")
    w, h = A4
    cols, rows, margin = 3, 4, 22
    cw, ch = (w - 2 * margin) / cols, (h - 2 * margin) / rows
    logo = _brand_bytes(LOGO_PNG)
    logo_reader = ImageReader(BytesIO(logo)) if logo else None
    event = batch.event
    when = timezone.localtime(event.date).strftime("%d %b %Y, %I:%M %p")
    per_page = cols * rows
    for i, t in enumerate(tickets):
        if i and i % per_page == 0:
            c.showPage()
        col, row = i % cols, (i % per_page) // cols
        x, y = margin + col * cw, h - margin - (row + 1) * ch
        c.setStrokeColor(colors.HexColor("#BBBBBB"))
        c.setDash(3, 3)
        c.rect(x, y, cw, ch, stroke=1, fill=0)
        c.setDash()
        cx = x + cw / 2
        if logo_reader:
            lw = 64
            c.drawImage(logo_reader, cx - lw / 2, y + ch - 8 - lw * LOGO_RATIO, width=lw, height=lw * LOGO_RATIO,
                        mask="auto")
        qr = 104
        c.drawImage(ImageReader(BytesIO(qr_png_bytes(t.qr_payload, box_size=6))), cx - qr / 2, y + 44, width=qr, height=qr)
        c.setFillColor(BRAND_DARK)
        c.setFont("Helvetica-Bold", 9.5)
        c.drawCentredString(cx, y + 33, t.display_number)
        c.setFont("Helvetica", 7.5)
        name = event.name if len(event.name) <= 30 else event.name[:28].rstrip() + "…"
        c.drawCentredString(cx, y + 22, f"{name} · {t.ticket_type.name[:16]}")
        c.setFillColor(colors.HexColor("#555555"))
        c.drawCentredString(cx, y + 12, when)
    if not tickets:
        c.setFont("Helvetica", 12)
        c.drawString(margin, h - 60, "No active QR codes in this batch.")
    c.save()
    return buf.getvalue()




# ---------------------------------------------------------------------------
# Printed tickets from a designer's artwork (TicketDesign)
# One standard size for every design; the designer leaves the QR box empty and the system
# puts each ticket's QR code + number there. All measurements: mm from the TOP-LEFT corner.
# ---------------------------------------------------------------------------
from reportlab.lib.units import mm  # noqa: E402

DESIGN_SIZE_MM = (190, 65)                 # width x height of one ticket
DESIGN_QR_BOX_MM = (139, 5, 45, 55)        # left, top, width, height of the empty QR box
DESIGN_SAFE_MM = 3                         # keep text this far from the cut edge
DESIGN_DPI = 300
_px = lambda v: round(v / 25.4 * DESIGN_DPI)  # noqa: E731
DESIGN_PX = (_px(DESIGN_SIZE_MM[0]), _px(DESIGN_SIZE_MM[1]))      # 2244 x 768
DESIGN_QR_BOX_PX = tuple(_px(v) for v in DESIGN_QR_BOX_MM)        # 1642, 59, 531, 650
DESIGN_QR_MM = 40                          # QR code size inside the box
DESIGNS_PER_PAGE = 4                       # on A4 portrait


def design_spec():
    """Numbers shown to the admin / designer (also used by the page's preview overlay)."""
    W, H = DESIGN_SIZE_MM
    L, T, BW, BH = DESIGN_QR_BOX_MM
    return {
        "w_mm": W, "h_mm": H, "w_px": DESIGN_PX[0], "h_px": DESIGN_PX[1], "dpi": DESIGN_DPI,
        "box_left_mm": L, "box_top_mm": T, "box_w_mm": BW, "box_h_mm": BH,
        "box_right_mm": W - L - BW, "box_bottom_mm": H - T - BH,
        "box_left_px": DESIGN_QR_BOX_PX[0], "box_top_px": DESIGN_QR_BOX_PX[1],
        "box_w_px": DESIGN_QR_BOX_PX[2], "box_h_px": DESIGN_QR_BOX_PX[3],
        "safe_mm": DESIGN_SAFE_MM, "qr_mm": DESIGN_QR_MM, "per_page": DESIGNS_PER_PAGE,
        # percentages for the CSS preview overlay
        "box_left_pct": round(L / W * 100, 3), "box_top_pct": round(T / H * 100, 3),
        "box_w_pct": round(BW / W * 100, 3), "box_h_pct": round(BH / H * 100, 3),
    }


def _design_image(design):
    """The artwork as an RGB PIL image (alpha flattened on white), at most the standard pixel size."""
    from PIL import Image, ImageOps
    with design.image.open("rb") as fh:
        img = Image.open(fh)
        img.load()
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, "white")
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    if img.width > DESIGN_PX[0]:
        img = img.resize(DESIGN_PX, Image.LANCZOS)
    return img


def _design_reader(design):
    """The artwork as a print-ready JPEG reader for the PDF."""
    buf = BytesIO()
    _design_image(design).save(buf, format="JPEG", quality=92)
    return ImageReader(BytesIO(buf.getvalue()))


def _pil_font(size, bold=False):
    from PIL import ImageFont
    for name in (("arialbd.ttf", "DejaVuSans-Bold.ttf") if bold else ("arial.ttf", "DejaVuSans.ttf")):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _qr_image(t, px):
    from PIL import Image
    with Image.open(BytesIO(qr_png_bytes(t.qr_payload, box_size=10))) as q:
        return q.convert("RGB").resize((px, px), Image.NEAREST)


def _design_ticket_png(art, t):
    """One ticket as an image: the artwork (standard size) with the QR box filled in,
    matching the PDF layout (QR 40 mm, number and 'Scan at entry' below)."""
    from PIL import ImageDraw
    img = art.copy()
    d = ImageDraw.Draw(img)
    L, T, BW, BH = DESIGN_QR_BOX_PX
    d.rounded_rectangle([L, T, L + BW, T + BH], radius=_px(2), fill="white")
    q = _px(DESIGN_QR_MM)
    cx = L + BW // 2
    img.paste(_qr_image(t, q), (cx - q // 2, T + _px(2.5)))
    top = DESIGN_QR_BOX_MM[1]
    d.text((cx, _px(top + 48)), t.display_number, fill="#141414", font=_pil_font(_px(3.2), True), anchor="ms")
    d.text((cx, _px(top + 52)), "Scan at entry \u00b7 valid once", fill="#555555", font=_pil_font(_px(2.1)),
           anchor="ms")
    return img


def _plain_qr_png(t):
    """QR-only image for one ticket (no design): QR code with the ticket number underneath."""
    from PIL import Image, ImageDraw
    q = 600
    img = Image.new("RGB", (q + 40, q + 110), "white")
    img.paste(_qr_image(t, q), (20, 20))
    d = ImageDraw.Draw(img)
    d.text((img.width // 2, q + 62), t.display_number, fill="#141414", font=_pil_font(34, True), anchor="ms")
    d.text((img.width // 2, q + 96), "Scan at entry \u00b7 valid once", fill="#555555", font=_pil_font(22),
           anchor="ms")
    return img


def render_tickets_png_zip(batch, design=None):
    """ZIP with one PNG per active ticket (designed ticket at 300 DPI, or plain QR when no design).
    Returns an open temporary file positioned at the start (spills to disk for big batches)."""
    import tempfile
    import zipfile
    from PIL import Image
    tickets = batch.tickets.exclude(status="CANCELLED").order_by("ticket_number")
    art = None
    if design:
        art = _design_image(design)
        if art.size != DESIGN_PX:
            art = art.resize(DESIGN_PX, Image.LANCZOS)
    out = tempfile.SpooledTemporaryFile(max_size=50 * 1024 * 1024)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as z:  # PNGs are already compressed
        for t in tickets.iterator():
            img = _design_ticket_png(art, t) if art is not None else _plain_qr_png(t)
            buf = BytesIO()
            img.save(buf, format="PNG", dpi=(DESIGN_DPI, DESIGN_DPI), compress_level=6)
            z.writestr(f"{t.display_number}.png", buf.getvalue())
    out.seek(0)
    return out


def _draw_qr_box(c, t, x, y_top):
    """White QR box at its standard place on a ticket whose top-left corner is (x, y_top), in points."""
    L, T, BW, BH = DESIGN_QR_BOX_MM
    bx, by = x + L * mm, y_top - (T + BH) * mm
    c.setFillColor(colors.white)
    c.roundRect(bx, by, BW * mm, BH * mm, 2 * mm, stroke=0, fill=1)
    q = DESIGN_QR_MM * mm
    cx = bx + BW * mm / 2
    c.drawImage(ImageReader(BytesIO(qr_png_bytes(t.qr_payload, box_size=10))), cx - q / 2,
                y_top - (T + 2.5) * mm - q, width=q, height=q)
    c.setFillColor(BRAND_DARK)
    c.setFont("Helvetica-Bold", 9)
    c.drawCentredString(cx, y_top - (T + 48) * mm, t.display_number)
    c.setFont("Helvetica", 6)
    c.setFillColor(colors.HexColor("#555555"))
    c.drawCentredString(cx, y_top - (T + 52) * mm, "Scan at entry · valid once")


def render_design_tickets(batch, design):
    """Printable A4 PDF: the designer's artwork with each ticket's QR code in the QR box,
    4 tickets per page at the real size (190 x 65 mm) with cut marks."""
    tickets = list(batch.tickets.exclude(status="CANCELLED").order_by("ticket_number"))
    art = _design_reader(design)
    W, H = DESIGN_SIZE_MM[0] * mm, DESIGN_SIZE_MM[1] * mm
    pw, ph = A4
    x = (pw - W) / 2
    gap = (ph - DESIGNS_PER_PAGE * H) / (DESIGNS_PER_PAGE + 1)
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle(f"{batch.event.name} - {design.name} (batch {batch.pk})")
    for i, t in enumerate(tickets):
        slot = i % DESIGNS_PER_PAGE
        if i and slot == 0:
            c.showPage()
        y_top = ph - gap - slot * (H + gap)
        c.drawImage(art, x, y_top - H, width=W, height=H)
        _draw_qr_box(c, t, x, y_top)
        c.setStrokeColor(colors.HexColor("#AAAAAA"))  # cut marks in the side margins
        c.setLineWidth(0.4)
        for my in (y_top, y_top - H):
            c.line(x - 8 * mm, my, x - 2 * mm, my)
            c.line(x + W + 2 * mm, my, x + W + 8 * mm, my)
        for mx in (x, x + W):
            if slot == 0:
                c.line(mx, y_top + 2 * mm, mx, min(y_top + 6 * mm, ph))
            if slot == DESIGNS_PER_PAGE - 1 or i == len(tickets) - 1:
                c.line(mx, y_top - H - 2 * mm, mx, y_top - H - 6 * mm)
    if not tickets:
        c.setFont("Helvetica", 12)
        c.drawString(40, ph - 60, "No active QR codes in this batch.")
    c.save()
    return buf.getvalue()


def render_design_template_png():
    """Artboard for designers: 2244 x 768 px (190 x 65 mm @ 300 DPI) with the QR box marked."""
    from PIL import Image, ImageDraw
    W, H = DESIGN_PX
    L, T, BW, BH = DESIGN_QR_BOX_PX
    safe = _px(DESIGN_SAFE_MM)
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)

    font = _pil_font

    for x0 in range(safe, W - safe, 24):  # dashed safe-area line
        d.line([(x0, safe), (min(x0 + 12, W - safe), safe)], fill="#9CA3AF", width=2)
        d.line([(x0, H - safe), (min(x0 + 12, W - safe), H - safe)], fill="#9CA3AF", width=2)
    for y0 in range(safe, H - safe, 24):
        d.line([(safe, y0), (safe, min(y0 + 12, H - safe))], fill="#9CA3AF", width=2)
        d.line([(W - safe, y0), (W - safe, min(y0 + 12, H - safe))], fill="#9CA3AF", width=2)
    d.rectangle([0, 0, W - 1, H - 1], outline="#111827", width=3)
    d.rectangle([L, T, L + BW, T + BH], fill="#FDE2E2", outline="#DC2626", width=5)
    for k in range(-BH, BW, 40):  # hatch
        d.line([(L + max(k, 0), T + max(-k, 0)), (L + min(k + BH, BW), T + min(BH, BW - k))], fill="#F8B4B4", width=3)
    cx = L + BW // 2
    for text, size, bold, dy in (("QR AREA", 64, True, -110), ("leave empty", 40, False, -40),
                                 (f"{DESIGN_QR_BOX_MM[2]} x {DESIGN_QR_BOX_MM[3]} mm", 40, True, 30),
                                 (f"{BW} x {BH} px", 34, False, 85)):
        f = font(size, bold)
        d.text((cx, T + BH // 2 + dy), text, fill="#991B1B", font=f, anchor="mm")
    s = design_spec()
    lines = [("MeroTicket - ticket design template", 52, True),
             (f"Ticket: {s['w_mm']} x {s['h_mm']} mm  =  {s['w_px']} x {s['h_px']} px at {s['dpi']} DPI", 36, False),
             (f"QR box: {s['box_left_mm']} mm from left, {s['box_top_mm']} mm from top, "
              f"{s['box_w_mm']} x {s['box_h_mm']} mm", 36, False),
             (f"Keep text inside the dashed line ({s['safe_mm']} mm from the edge).", 36, False),
             ("Design anything outside the red box. Delete this guide text before export.", 36, False)]
    y = 150
    for text, size, bold in lines:
        d.text((120, y), text, fill="#374151", font=font(size, bold))
        y += size + 30
    buf = BytesIO()
    img.save(buf, format="PNG", dpi=(DESIGN_DPI, DESIGN_DPI))
    return buf.getvalue()


def render_design_template_pdf():
    """A4 landscape spec sheet for designers: the ticket at real size with every measurement."""
    from reportlab.lib.pagesizes import landscape
    s = design_spec()
    W, H = s["w_mm"] * mm, s["h_mm"] * mm
    L, T, BW, BH = (v * mm for v in DESIGN_QR_BOX_MM)
    pw, ph = landscape(A4)
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=landscape(A4))
    c.setTitle("MeroTicket ticket design template")
    x, y_top = (pw - W) / 2, ph - 40 * mm
    c.setFillColor(BRAND_DARK)
    c.setFont("Helvetica-Bold", 16)
    c.drawString(x, ph - 18 * mm, "MeroTicket - printed ticket design template")
    c.setFont("Helvetica", 9.5)
    c.setFillColor(colors.HexColor("#555555"))
    c.drawString(x, ph - 24 * mm, "Shown at real size (print at 100%, no scaling). All measurements from the top-left corner.")

    c.setStrokeColor(BRAND_DARK)
    c.setLineWidth(0.8)
    c.rect(x, y_top - H, W, H, stroke=1, fill=0)
    sm = s["safe_mm"] * mm
    c.setStrokeColor(colors.HexColor("#9CA3AF"))
    c.setDash(3, 2)
    c.rect(x + sm, y_top - H + sm, W - 2 * sm, H - 2 * sm, stroke=1, fill=0)
    c.setDash()
    c.setFillColor(colors.HexColor("#FDE2E2"))
    c.setStrokeColor(colors.HexColor("#DC2626"))
    c.rect(x + L, y_top - T - BH, BW, BH, stroke=1, fill=1)
    c.setFillColor(colors.HexColor("#991B1B"))
    cx, cy = x + L + BW / 2, y_top - T - BH / 2
    c.setFont("Helvetica-Bold", 13)
    c.drawCentredString(cx, cy + 6, "QR AREA")
    c.setFont("Helvetica", 8)
    c.drawCentredString(cx, cy - 6, "leave empty")
    c.drawCentredString(cx, cy - 17, f"{s['box_w_mm']} x {s['box_h_mm']} mm")
    c.setFillColor(colors.HexColor("#9CA3AF"))
    c.setFont("Helvetica", 9)
    c.drawCentredString(x + (L - 0) / 2, cy, "Your design (any layout, photo, sponsors...)")

    def dim(x1, y1, x2, y2, label, off_x=0, off_y=0):
        c.setStrokeColor(colors.HexColor("#2563EB"))
        c.setFillColor(colors.HexColor("#2563EB"))
        c.setLineWidth(0.5)
        c.line(x1, y1, x2, y2)
        for px_, py_ in ((x1, y1), (x2, y2)):
            if x1 == x2:
                c.line(px_ - 2, py_, px_ + 2, py_)
            else:
                c.line(px_, py_ - 2, px_, py_ + 2)
        c.setFont("Helvetica", 7.5)
        c.drawCentredString((x1 + x2) / 2 + off_x, (y1 + y2) / 2 + off_y, label)

    dim(x, y_top + 6 * mm, x + W, y_top + 6 * mm, f"{s['w_mm']} mm", off_y=2)
    dim(x - 6 * mm, y_top, x - 6 * mm, y_top - H, f"{s['h_mm']} mm", off_x=-8 * mm)
    dim(x, y_top - H - 6 * mm, x + L, y_top - H - 6 * mm, f"{s['box_left_mm']} mm", off_y=-9)
    dim(x + L, y_top - H - 6 * mm, x + L + BW, y_top - H - 6 * mm, f"{s['box_w_mm']} mm", off_y=-9)
    dim(x + L + BW, y_top - H - 6 * mm, x + W, y_top - H - 6 * mm, f"{s['box_right_mm']} mm", off_y=-9)
    dim(x + W + 6 * mm, y_top, x + W + 6 * mm, y_top - T, f"{s['box_top_mm']} mm", off_x=8 * mm)
    dim(x + W + 6 * mm, y_top - T, x + W + 6 * mm, y_top - T - BH, f"{s['box_h_mm']} mm", off_x=8 * mm)
    dim(x + W + 6 * mm, y_top - T - BH, x + W + 6 * mm, y_top - H, f"{s['box_bottom_mm']} mm", off_x=8 * mm)

    notes = [
        f"Ticket size: {s['w_mm']} x {s['h_mm']} mm (landscape). Export {s['w_px']} x {s['h_px']} px at {s['dpi']} DPI, "
        "PNG or JPG, RGB. No bleed needed.",
        f"QR area: {s['box_w_mm']} x {s['box_h_mm']} mm, {s['box_left_mm']} mm from the left and {s['box_top_mm']} mm "
        f"from the top (pixels: x {s['box_left_px']}, y {s['box_top_px']}, {s['box_w_px']} x {s['box_h_px']}).",
        "The system fills that area white and prints the QR code, ticket number and 'Scan at entry' inside it. "
        "Anything drawn there is covered.",
        "A frame or border may go just outside the QR area. Keep the area itself plain so the code scans well.",
        f"Keep text and logos at least {s['safe_mm']} mm from the edges (dashed line); tickets are cut by hand.",
        "Put the event name, date, time, venue, ticket type, price, photos and sponsor logos anywhere in your design.",
        f"Printing: {s['per_page']} tickets per A4 sheet with cut marks.",
    ]
    c.setFillColor(BRAND_DARK)
    c.setFont("Helvetica-Bold", 11)
    ny = y_top - H - 22 * mm
    c.drawString(x, ny, "Rules for the designer")
    c.setFont("Helvetica", 9.5)
    for n in notes:
        ny -= 15
        c.drawString(x, ny, "•  " + n)
    c.save()
    return buf.getvalue()
