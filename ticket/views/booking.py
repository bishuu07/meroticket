import base64
import json
import logging
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

from django.contrib import messages
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.cache import cache
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from PIL import Image, ImageDraw, ImageFont

from ._utils import safe_next
from ..forms import CheckoutForm, CouponForm, RefundRequestForm
from ..models import (
    Cart, CartItem, Coupon, Event, FonepayQRRequest, PaymentLog, PaymentOrder, Ticket, TicketType, Wishlist,
)
from ..payments import (
    GatewayError, fonepay_banks, fonepay_create_qr, fonepay_paid_amount, fonepay_status, khalti_initiate, khalti_lookup,
)
from ..reconcile import check_order_payment, record_gateway_success
from ..services import (
    LOGO_PNG, OrderError, _brand_bytes, build_lines, create_order, ensure_hold, log_payment, price_lines, transfer_ticket,
    qr_png_bytes, render_tickets_pdf, send_mail_safe, send_tickets_email,
)

logger = logging.getLogger("ticket")

DIRECT_KEY = "direct_selection"
DIRECT_COUPON_KEY = "direct_coupon"


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _get_cart(user):
    cart, _ = Cart.objects.get_or_create(user=user)
    return cart


def _cart_lines(cart):
    return [(i.ticket_type, i.quantity) for i in cart.items.select_related("ticket_type__event")]


def _quantities_from_post(post):
    """Read qty_<ticket_type_id> fields from the event detail form."""
    selection = {}
    for key, value in post.items():
        if key.startswith("qty_"):
            qty = _int(value)
            tt_id = _int(key[4:])
            if qty > 0 and tt_id:
                selection[tt_id] = qty
    if not selection and post.get("ticket_type_id"):
        selection[_int(post["ticket_type_id"])] = max(1, _int(post.get("qty"), 1))
    return selection


def _direct_lines(request):
    selection = request.session.get(DIRECT_KEY) or {}
    tts = TicketType.objects.select_related("event").in_bulk([_int(k) for k in selection])
    return [(tts[_int(k)], q) for k, q in selection.items() if _int(k) in tts]


# ---------------------------------------------------------------------------
# Cart
# ---------------------------------------------------------------------------
@login_required
def cart_view(request):
    cart = _get_cart(request.user)
    items = list(cart.items.select_related("ticket_type__event"))
    lines = [(i.ticket_type, i.quantity, i.unit_price) for i in items]
    subtotal, discount, total, coupon = price_lines(lines, cart.coupon) if lines else (0, 0, 0, None)
    if cart.coupon and not coupon and lines:
        messages.warning(request, f"Coupon {cart.coupon.code} no longer applies and was removed.")
        cart.coupon = None
        cart.save(update_fields=["coupon"])
    problems = {i.pk: _line_problem(i.ticket_type, i.quantity) for i in items}
    return render(request, "ticket/cart.html", {
        "cart": cart, "items": items, "subtotal": subtotal, "discount": discount, "total": total,
        "coupon": coupon, "coupon_form": CouponForm(), "problems": problems,
        "has_problems": any(problems.values()),
    })


def _line_problem(tt, qty):
    if not tt.is_on_sale:
        return "No longer available"
    if qty > tt.available_now:
        pp = tt.active_phase_price
        if pp is not None and pp.seats_left is not None and pp.seats_left < tt.limit:
            return f"Only {tt.available_now} left at the {pp.phase.name} price"
        return "Not enough tickets available" if tt.available_now > 0 else "Sold out"
    if qty > tt.max_per_order:
        return f"Max {tt.max_per_order} per order"
    return ""


@require_POST
def cart_add(request):
    selection = _quantities_from_post(request.POST)
    if not selection:
        messages.error(request, "Choose at least one ticket.")
        return redirect(safe_next(request, reverse("event_list")))

    action = request.POST.get("action", "cart")
    if action == "buy" or not request.user.is_authenticated:
        # Buy Now (also used for guests): go straight to checkout
        request.session[DIRECT_KEY] = {str(k): v for k, v in selection.items()}
        request.session.pop(DIRECT_COUPON_KEY, None)
        return redirect(reverse("checkout") + "?direct=1")

    cart = _get_cart(request.user)
    added = 0
    for tt_id, qty in selection.items():
        tt = TicketType.objects.filter(pk=tt_id).select_related("event").first()
        if not tt or not tt.is_on_sale:
            messages.error(request, "That ticket is not available.")
            continue
        item, created = CartItem.objects.get_or_create(cart=cart, ticket_type=tt, defaults={"quantity": 0})
        item.quantity = min(item.quantity + qty, tt.max_purchasable)
        item.save()
        added += qty
    if added:
        messages.success(request, f"Added {added} ticket{'s' if added > 1 else ''} to your cart.")
    return redirect("cart")


@login_required
@require_POST
def cart_update(request, item_id):
    item = get_object_or_404(CartItem, pk=item_id, cart__user=request.user)
    qty = _int(request.POST.get("quantity"), item.quantity)
    if qty <= 0:
        item.delete()
    else:
        item.quantity = min(qty, max(1, item.ticket_type.max_purchasable))
        item.save()
    return redirect("cart")


@login_required
@require_POST
def cart_remove(request, item_id):
    CartItem.objects.filter(pk=item_id, cart__user=request.user).delete()
    messages.info(request, "Item removed from cart.")
    return redirect("cart")


@login_required
@require_POST
def wishlist_move_to_cart(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    tt = next((t for t in event.ticket_types.all() if t.is_on_sale), None)
    if not tt:
        messages.error(request, "No tickets are currently on sale for this event.")
        return redirect("wishlist")
    cart = _get_cart(request.user)
    CartItem.objects.get_or_create(cart=cart, ticket_type=tt, defaults={"quantity": 1})
    Wishlist.objects.filter(user=request.user, event=event).delete()
    messages.success(request, f"Moved '{event.name}' ({tt.name}) to your cart. Adjust the ticket type there if needed.")
    return redirect("cart")


def _apply_coupon(request, code, lines):
    coupon = Coupon.objects.filter(code__iexact=code.strip()).first()
    if not coupon:
        return None, "Invalid coupon code."
    subtotal = sum((p * q for _, q, p in lines), 0)
    ok, msg = coupon.validate(subtotal, {tt.event_id for tt, _, _ in lines})
    return (coupon if ok else None), msg


@require_POST
def coupon_apply(request):
    direct = request.POST.get("direct") == "1"
    if request.POST.get("remove"):
        if direct:
            request.session.pop(DIRECT_COUPON_KEY, None)
        elif request.user.is_authenticated:
            Cart.objects.filter(user=request.user).update(coupon=None)
        messages.info(request, "Coupon removed.")
        return redirect(safe_next(request, reverse("cart")))

    form = CouponForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a coupon code.")
        return redirect(safe_next(request, reverse("cart")))

    if direct:
        raw = _direct_lines(request)
    elif request.user.is_authenticated:
        raw = _cart_lines(_get_cart(request.user))
    else:
        raw = []
    lines = [(tt, q, tt.current_price) for tt, q in raw]
    coupon, msg = _apply_coupon(request, form.cleaned_data["code"], lines)
    if coupon:
        if direct:
            request.session[DIRECT_COUPON_KEY] = coupon.code
        else:
            Cart.objects.filter(user=request.user).update(coupon=coupon)
        messages.success(request, f"Coupon {coupon.code} applied.")
    else:
        messages.error(request, msg)
    return redirect(safe_next(request, reverse("cart")))


# ---------------------------------------------------------------------------
# Checkout & payment
# ---------------------------------------------------------------------------
def buy_ticket(request, tickettype_id):
    """Legacy 'Buy' link (/buy/<id>/?qty=N) → direct checkout."""
    get_object_or_404(TicketType, pk=tickettype_id)
    qty = max(1, _int(request.GET.get("qty"), 1))
    request.session[DIRECT_KEY] = {str(tickettype_id): qty}
    request.session.pop(DIRECT_COUPON_KEY, None)
    return redirect(reverse("checkout") + "?direct=1")


def checkout(request):
    direct = request.GET.get("direct") == "1" or request.POST.get("direct") == "1"
    if direct:
        raw = _direct_lines(request)
        code = request.session.get(DIRECT_COUPON_KEY)
        coupon = Coupon.objects.filter(code=code).first() if code else None
    else:
        if not request.user.is_authenticated:
            return redirect(reverse("login") + "?next=" + reverse("checkout"))
        cart = _get_cart(request.user)
        raw = _cart_lines(cart)
        coupon = cart.coupon

    if not raw:
        messages.info(request, "Your selection is empty. Pick some tickets first.")
        return redirect("event_list")

    try:
        lines = build_lines(raw)
    except OrderError as exc:
        messages.error(request, str(exc))
        return redirect("cart" if not direct else "event_list")

    subtotal, discount, total, coupon = price_lines(lines, coupon)

    user = request.user
    initial = {}
    if user.is_authenticated:
        initial = {"name": user.get_full_name() or user.username, "email": user.email,
                   "phone": getattr(getattr(user, "profile", None), "phone", "")}
    form = CheckoutForm(request.POST or None, initial=initial)

    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        try:
            order = create_order(lines=lines, name=d["name"], phone=d["phone"], email=d["email"],
                                 user=user, coupon=coupon, from_cart=not direct)
        except OrderError as exc:
            messages.error(request, str(exc))
            return redirect(request.get_full_path())
        if direct:
            request.session.pop(DIRECT_KEY, None)
            request.session.pop(DIRECT_COUPON_KEY, None)
        if d.get("payment_method"):
            return _start_payment(request, order, d["payment_method"])
        return redirect("order_pay", public_id=order.public_id)

    return render(request, "ticket/checkout.html", {
        "form": form, "lines": [(tt, q, p, p * q) for tt, q, p in lines],
        "subtotal": subtotal, "discount": discount, "total": total, "coupon": coupon,
        "direct": direct, "coupon_form": CouponForm(), "banner_event": lines[0][0].event,
        "policy_events": list({tt.event_id: tt.event for tt, _, _ in lines}.values()),
        "show_guest": request.method == "POST",
    })


def _start_payment(request, order, method):
    if order.is_verified or order.status != PaymentOrder.STATUS_PENDING:
        return redirect(order.get_absolute_url())
    # Never let a customer pay twice: first ask the gateway about any earlier attempt.
    if order.has_gateway_attempt:
        state = check_order_payment(order, force=True)
        if state == "paid":
            messages.success(request, "Good news - your earlier payment went through. Here are your tickets!")
            return redirect(order.get_absolute_url())
        if state == "flagged":
            return redirect(order.get_absolute_url())
        if state == "processing":
            messages.warning(request, "Your previous payment is still being processed by the bank. "
                                      "Please wait a minute - do not pay again.")
            return redirect("order_pay", public_id=order.public_id)
    try:
        ensure_hold(order)
    except OrderError as exc:
        messages.error(request, str(exc))
        return redirect("order_pay", public_id=order.public_id)
    if method == "khalti":
        try:
            url = khalti_initiate(request, order)
        except GatewayError as exc:
            log_payment(order, "khalti", "initiate_failed", "", "error", payload={"error": str(exc)})
            messages.error(request, str(exc))
            return redirect("order_pay", public_id=order.public_id)
        log_payment(order, "khalti", "initiate", order.pidx, "initiated", amount=order.amount_due)
        return redirect(url)
    return redirect("order_pay_fonepay", public_id=order.public_id)


def _get_order(public_id):
    return get_object_or_404(PaymentOrder, public_id=public_id)


def order_pay(request, public_id):
    order = _get_order(public_id)
    if order.is_verified or order.status != PaymentOrder.STATUS_PENDING:
        return redirect(order.get_absolute_url())
    if request.method == "POST":
        method = request.POST.get("method")
        if method in ("khalti", "fonepay"):
            return _start_payment(request, order, method)
        messages.error(request, "Please select a payment method.")
    state = None
    if request.method == "GET" and order.has_gateway_attempt:
        state = check_order_payment(order)
        if state in ("paid", "flagged"):
            return redirect(order.get_absolute_url())
    events = order.events
    return render(request, "ticket/payment.html", {
        "order": order, "lines": [(tt, q, p, p * q) for tt, q, p in order.get_lines()],
        "banner_event": events[0] if events else None,
        "processing": state == "processing",
    })


@require_POST
def order_status(request, public_id):
    """Polled by the payment page while a bank payment is processing."""
    order = _get_order(public_id)
    state = check_order_payment(order) if not order.is_verified else "paid"
    if state in ("paid", "flagged"):
        return JsonResponse({"status": state, "redirect": order.get_absolute_url()})
    return JsonResponse({"status": state})


def order_pay_fonepay(request, public_id):
    order = _get_order(public_id)
    if order.is_verified or order.status != PaymentOrder.STATUS_PENDING:
        return redirect(order.get_absolute_url())
    req = None
    if request.method != "POST" and order.fonepay_request_id and order.fonepay_request.status == "pending":
        req = order.fonepay_request
    if req is None:
        if order.has_gateway_attempt:
            state = check_order_payment(order, force=True)
            if state in ("paid", "flagged"):
                return redirect(order.get_absolute_url())
        try:
            ensure_hold(order)
            req = fonepay_create_qr(order)
        except OrderError as exc:
            messages.error(request, str(exc))
            return redirect("order_pay", public_id=order.public_id)
        except GatewayError as exc:
            log_payment(order, "fonepay", "initiate_failed", "", "error", payload={"error": str(exc)})
            messages.error(request, str(exc))
            return redirect("order_pay", public_id=order.public_id)
        log_payment(order, "fonepay", "initiate", req.prn, "qr_created", amount=req.amount)
    banks = [
        {"name": b.get("bankName", ""), "icon": b.get("bankIcon", ""),
         "scheme": b.get("intentScheme", ""), "package": b.get("packageName", "")}
        for b in fonepay_banks()
    ]
    # The QR is drawn here, not in the browser: FonePay's v2 payload (200+ chars) crashed the
    # qrcodejs library with "code length overflow", which also stopped the page's status polling.
    try:
        qr_png = base64.b64encode(qr_png_bytes(req.qr_message, box_size=6)).decode() if req.qr_message else ""
    except Exception:
        logger.exception("Could not draw FonePay QR for %s", order.purchase_order_id)
        qr_png = ""  # the page still works: bank-app links + "Start a new payment"
    return render(request, "ticket/payment_fonepay.html", {
        "order": order, "fp": req, "banks": banks, "qr_png": qr_png,
        "fp_data": {"qr": req.qr_message, "ws": req.websocket_url or "", "banks": banks},
    })


@require_POST
def order_fonepay_status(request, public_id):
    order = _get_order(public_id)
    if order.is_verified:
        return JsonResponse({"status": "success", "redirect": order.get_absolute_url()})
    req = order.fonepay_request
    if not req:
        return JsonResponse({"status": "unknown"}, status=400)
    return JsonResponse(_check_fonepay(req, order))


def _check_fonepay(req, order):
    try:
        status, data = fonepay_status(req.prn)
    except GatewayError:
        return {"status": "pending"}
    if status == "success":
        req.status = "success"
        req.raw_response = data
        req.save(update_fields=["status", "raw_response", "updated_at"])
        txn = data.get("fonepayTraceId") or data.get("fonepayBatchId") or data.get("uniqueId") or req.prn
        result = record_gateway_success(order, "fonepay", txn, data, paid_amount=fonepay_paid_amount(req, data))
        if result == "error":
            return {"status": "failed", "message": "Payment received - we are issuing your tickets. "
                                                   "Please check My Bookings in a few minutes."}
        return {"status": "success", "redirect": order.get_absolute_url()}
    if status == "failed":
        req.status = "failed"
        req.save(update_fields=["status", "updated_at"])
        return {"status": "failed", "message": "Payment failed. Please try again."}
    return {"status": "pending"}


@csrf_exempt
@require_POST
def check_fonepay_qr_status(request):
    """Legacy polling endpoint ({"prn": ...}). Only verifies with FonePay."""
    try:
        prn = json.loads(request.body).get("prn")
    except (ValueError, AttributeError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    req = FonepayQRRequest.objects.filter(prn=prn).select_related("payment_order").first()
    if not req or not req.payment_order:
        return JsonResponse({"error": "Unknown prn"}, status=404)
    result = _check_fonepay(req, req.payment_order)
    return JsonResponse({"prn": prn, "paymentStatus": result["status"], **result})


def khalti_callback(request):
    """Khalti return URL. The money state is always confirmed server-side with the lookup API."""
    pidx = request.GET.get("pidx")
    if not pidx:
        messages.error(request, "Missing payment reference.")
        return redirect("home")
    order = PaymentOrder.objects.filter(pidx=pidx).first()
    if not order:
        log = PaymentLog.objects.filter(gateway="khalti", event="initiate", reference=pidx).select_related("order").first()
        order = log.order if log else None
    if not order:
        logger.error("Khalti callback for unknown pidx %s: %s", pidx, request.GET.dict())
        messages.error(request, "We couldn't match this payment to an order. If money was deducted, "
                                f"contact us with reference {pidx} and we will sort it out.")
        return redirect("home")
    log_payment(order, "khalti", "callback", pidx, request.GET.get("status", ""), payload=request.GET.dict())

    try:
        lookup = khalti_lookup(pidx)
    except GatewayError:
        # Our server could not reach Khalti right now - the payment page keeps re-checking,
        # and the reconcile job will catch it too.
        messages.warning(request, "We are confirming your payment with Khalti. This page will update automatically.")
        return redirect("order_pay", public_id=order.public_id)

    status = lookup.get("status")
    log_payment(order, "khalti", "lookup", pidx, status, payload=lookup)
    if status in ("Completed",):
        amount = Decimal(int(lookup.get("total_amount") or 0)) / 100
        result = record_gateway_success(order, "khalti", lookup.get("transaction_id") or pidx, lookup,
                                        paid_amount=amount)
        if result in ("issued", "already"):
            messages.success(request, "Payment successful! Your tickets are ready.")
        elif result == "flagged":
            messages.warning(request, "We received your payment but it needs a quick review by our team. "
                                      "We'll contact you shortly - no need to pay again.")
        else:
            messages.warning(request, "Payment received - we are issuing your tickets. "
                                      "If they don't appear in a few minutes, contact us. Do not pay again.")
        return redirect(order.get_absolute_url())
    if status == "Pending":
        messages.warning(request, "Your bank is still processing the payment. Please wait on this page - "
                                  "do not pay again.")
    elif status in ("User canceled", "Expired"):
        messages.info(request, f"Payment {status.lower()}. No money was taken - you can try again.")
    else:
        messages.warning(request, f"Payment status: {status}. If money was deducted, it will be matched "
                                  "automatically within a few minutes.")
    return redirect("order_pay", public_id=order.public_id)


# ---------------------------------------------------------------------------
# Order & ticket views
# ---------------------------------------------------------------------------
def _qr_b64(ticket):
    return base64.b64encode(qr_png_bytes(ticket.qr_payload, box_size=8)).decode()


def order_detail(request, public_id):
    order = _get_order(public_id)
    if order.user_id and request.user.is_authenticated and order.user_id != request.user.pk \
            and not request.user.is_staff:
        raise Http404
    if not order.is_verified and order.status == PaymentOrder.STATUS_PENDING:
        return redirect("order_pay", public_id=order.public_id)
    tickets = list(order.tickets.select_related("ticket_type__event", "user"))
    is_owner = request.user.is_authenticated and order.user_id == request.user.pk
    data = []
    for t in tickets:
        gone = bool(t.transferred_at) and t.user_id != getattr(request.user, "pk", None)
        data.append({"ticket": t, "transferred": gone, "qr_base64": None if gone else _qr_b64(t),
                     "can_transfer": is_owner and not gone and t.ticket_type.event.allow_transfers
                     and t.status == "VALID" and t.payment_status == "PAID" and not t.ticket_type.event.is_past})
    return render(request, "ticket/order_detail.html", {
        "order": order,
        "ticket_data": data,
        "refunds": order.refund_requests.all(),
        "is_owner": is_owner,
        "refund_opts": [dict(o, rule=o["event"].refund_text_for(*order.refund_rule(o["event"])))
                        for o in order.refund_options],
        "payout_choices": RefundRequestForm.base_fields["payout_method"].choices,
    })


def order_pdf(request, public_id):
    order = _get_order(public_id)
    tickets = list(order.tickets.filter(payment_status="PAID", transferred_at__isnull=True)
                   .select_related("ticket_type__event", "order"))
    if not tickets:
        raise Http404
    resp = HttpResponse(render_tickets_pdf(tickets), content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="tickets-{order.purchase_order_id}.pdf"'
    return resp


def _check_holder(request, ticket):
    """A transferred ticket can only be downloaded by its new holder (the sender's link stops working)."""
    if ticket.transferred_at and not (request.user.is_authenticated and
                                      (request.user.pk == ticket.user_id or request.user.is_staff)):
        raise Http404


def ticket_pdf(request, ticket_id):
    ticket = get_object_or_404(Ticket.objects.select_related("ticket_type__event", "order"), id=ticket_id)
    _check_holder(request, ticket)
    resp = HttpResponse(render_tickets_pdf([ticket]), content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="ticket-{ticket.display_number}.pdf"'
    return resp


def ticket_success(request, ticket_id):
    """Legacy URL: single ticket page → order page when possible."""
    ticket = get_object_or_404(Ticket, id=ticket_id)
    if ticket.order_id:
        return redirect(ticket.order.get_absolute_url())
    return render(request, "ticket/ticket_success.html", {
        "ticket_data": [{"ticket": ticket, "qr_base64": _qr_b64(ticket)}],
    })


def download_ticket_png(request, ticket_id):
    ticket = get_object_or_404(Ticket.objects.select_related("ticket_type__event"), id=ticket_id)
    _check_holder(request, ticket)
    event = ticket.ticket_type.event
    width, height = 800, 1100
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    try:
        title_font = ImageFont.truetype("arialbd.ttf", 40)
        text_font = ImageFont.truetype("arial.ttf", 28)
    except OSError:
        try:
            title_font = ImageFont.truetype("DejaVuSans-Bold.ttf", 40)
            text_font = ImageFont.truetype("DejaVuSans.ttf", 28)
        except OSError:
            title_font = text_font = ImageFont.load_default()

    draw.rectangle([0, 0, width, 130], fill="#141414")
    draw.rectangle([0, 130, width, 140], fill="#FFC20E")
    logo_bytes = _brand_bytes(LOGO_PNG)
    if logo_bytes:
        logo = Image.open(BytesIO(logo_bytes)).convert("RGBA")
        logo = logo.resize((220, round(220 * logo.height / logo.width)), Image.LANCZOS)
        image.paste(logo, (36, (130 - logo.height) // 2), logo)  # transparent edges blend into the band
        draw.text((width - 50, 65), "E-TICKET", font=title_font, fill="white", anchor="rm")
    else:
        draw.text((50, 40), "MERO TICKET · E-TICKET", font=title_font, fill="white")

    qr = Image.open(BytesIO(qr_png_bytes(ticket.qr_payload))).convert("RGB").resize((360, 360))
    image.paste(qr, ((width - 360) // 2, 180))

    when = timezone.localtime(event.date).strftime("%d %b %Y, %I:%M %p")
    y = 580
    for label, value in [
        ("Ticket", ticket.display_number), ("Event", event.name[:40]), ("Type", ticket.ticket_type.name),
        ("Date", when), ("Venue", (event.location or "-")[:40]),
        ("Holder", (ticket.purchaser_name or "-")[:40]), ("Price", f"Rs. {ticket.effective_price:,.0f}"),
    ]:
        draw.text((60, y), f"{label}:", font=text_font, fill="#666666")
        draw.text((220, y), str(value), font=text_font, fill="#111111")
        y += 52

    buf = BytesIO()
    image.save(buf, format="PNG")
    resp = HttpResponse(buf.getvalue(), content_type="image/png")
    resp["Content-Disposition"] = f'attachment; filename="ticket-{ticket.display_number}.png"'
    return resp


# ---------------------------------------------------------------------------
# Self-service: find a booking / resend tickets
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Find my booking (guests). Email and phone are not secret (friends know them), so they never
# show bookings directly: we email a link to the address on the order. The payment transaction
# ID only the payer has (Khalti / FonePay app, bank SMS) opens the booking directly, which also
# helps when the email and phone were both mistyped at checkout.
# ---------------------------------------------------------------------------
FIND_LINK_SALT = "find-booking"
FIND_LINK_MAX_AGE = 30 * 60          # the emailed link works for 30 minutes
FIND_LIMITS = {                      # (attempts, seconds)
    "contact_ip": (10, 3600),        # link requests from one visitor
    "contact_target": (3, 3600),     # links sent to one email / phone (no inbox flooding)
    "txn_ip": (10, 3600),            # transaction-ID guesses from one visitor
}


def _over_limit(kind, key):
    """Count one attempt; True when the limit for this kind/key is exceeded."""
    limit, window = FIND_LIMITS[kind]
    k = f"findbk:{kind}:{key}"
    if cache.add(k, 1, window):
        return False
    try:
        return cache.incr(k) > limit
    except ValueError:               # expired between add() and incr()
        cache.set(k, 1, window)
        return False


# Only bookings for events that are still to come (or happening now) are shown: past tickets are
# not needed and showing them would only expose more of the customer's history.
FIND_ACTIVE_GRACE = timedelta(hours=6)       # after the end time, people may still be at the venue
FIND_NO_END_GRACE = timedelta(hours=12)      # events without an end time: counted from the start


def _active_events():
    now = timezone.now()
    return Event.objects.filter(Q(end_date__gte=now - FIND_ACTIVE_GRACE) |
                                Q(end_date__isnull=True, date__gte=now - FIND_NO_END_GRACE))


def _selectable_events():
    """The events a customer can pick on Find my booking (public anyway: they are on the website)."""
    return _active_events().filter(active=True, status=Event.STATUS_APPROVED).order_by("date")


def _orders_for_events(qs, event_id=None):
    events = _active_events()
    if event_id:
        events = events.filter(pk=event_id)
    ids = list(events.values_list("pk", flat=True))
    return qs.filter(Q(items__ticket_type__event_id__in=ids) | Q(ticket_type__event_id__in=ids)).distinct()


def _visitor(request):
    return request.META.get("REMOTE_ADDR") or "unknown"


def _heal(orders):
    for o in orders:  # quietly issue tickets for any payment that never got confirmed
        if not o.is_verified and o.status == PaymentOrder.STATUS_PENDING and o.has_gateway_attempt:
            check_order_payment(o)
            o.refresh_from_db()
    return orders


def _send_find_links(request, emails, event=None):
    links = []
    for email in emails:
        token = signing.dumps({"e": email, "ev": event.pk if event else None}, salt=FIND_LINK_SALT)
        links.append((email, request.build_absolute_uri(reverse("find_booking_results", args=[token]))))

    def send():
        for email, link in links:
            send_mail_safe(
                "Your MeroTicket bookings",
                "Hello,\n\nSomeone (hopefully you) asked to see the MeroTicket bookings made with this email"
                + (f" for {event.name}" if event else " for upcoming events") + ".\n\n"
                f"Open your bookings (the link works for {FIND_LINK_MAX_AGE // 60} minutes):\n{link}\n\n"
                "If you did not ask for this, ignore this email. Your tickets stay safe: "
                "nobody can see them without this link.\n\nMeroTicket",
                [email])

    if getattr(settings, "FIND_BOOKING_ASYNC", True):
        import threading
        threading.Thread(target=send, daemon=True).start()   # same response time whether or not we found any
    else:
        send()


def find_booking(request):
    mode = request.POST.get("mode") or request.GET.get("mode") or "contact"
    ctx = {"mode": mode, "contact": "", "txn": "", "amount": "", "events": _selectable_events(), "event_id": ""}
    if request.method != "POST":
        return render(request, "ticket/find_booking.html", ctx)

    if mode == "txn":
        txn = (request.POST.get("txn") or "").strip().replace(" ", "")
        raw = (request.POST.get("amount") or "").strip().lower().replace(",", "").replace("rs.", "").replace("rs", "")
        ctx.update(txn=txn, amount=request.POST.get("amount") or "")
        try:
            amount = Decimal(raw.strip())
        except ArithmeticError:
            amount = None
        if not txn or amount is None:
            messages.error(request, "Enter the transaction ID and the amount you paid.")
        elif _over_limit("txn_ip", _visitor(request)):
            messages.error(request, "Too many attempts. Please try again in an hour, or contact us.")
        else:
            orders = [o for o in PaymentOrder.objects.filter(
                          Q(transaction_id__iexact=txn) |
                          Q(payment_logs__event="confirmed", payment_logs__reference__iexact=txn)).distinct()
                      if abs(Decimal(o.amount_due) - amount) < 1]
            if len(orders) == 1:
                return redirect(orders[0].get_absolute_url())
            if orders:
                ctx["orders"] = orders
            else:
                messages.error(request, "No paid booking matches this transaction ID and amount. If you paid in the "
                                        "last few minutes, wait 5 minutes and try again. Still stuck? Contact us "
                                        "with a screenshot of the payment.")
        return render(request, "ticket/find_booking.html", ctx)

    contact = (request.POST.get("contact") or "").strip()
    ctx["contact"] = contact
    event = None
    event_raw = (request.POST.get("event") or "").strip()
    if event_raw:
        event = _selectable_events().filter(pk=event_raw).first() if event_raw.isdigit() else None
        if event is None:
            messages.error(request, "Choose an upcoming event from the list.")
            return render(request, "ticket/find_booking.html", ctx)
        ctx["event_id"], ctx["event"] = event.pk, event
    digits = "".join(ch for ch in contact if ch.isdigit())
    if "@" in contact:
        target, query = contact.lower(), Q(email__iexact=contact)
    elif len(digits) >= 10:
        target, query = digits[-10:], Q(phone__endswith=digits[-10:])
    else:
        messages.error(request, "Enter the email or the 10-digit phone number you used when booking.")
        return render(request, "ticket/find_booking.html", ctx)
    if _over_limit("contact_ip", _visitor(request)):
        messages.error(request, "Too many attempts. Please try again in an hour, or contact us.")
        return render(request, "ticket/find_booking.html", ctx)
    if not _over_limit("contact_target", target):
        matches = _orders_for_events(PaymentOrder.objects.filter(query), event.pk if event else None)
        emails = sorted({e.strip().lower() for e in matches.exclude(email__isnull=True).exclude(email="")
                         .values_list("email", flat=True)[:200]})
        if emails:   # nothing upcoming = no email (past bookings are not sent)
            _send_find_links(request, emails[:5], event)
    # Same answer whether or not anything was found, so the page reveals nothing about anyone.
    ctx["sent"] = True
    return render(request, "ticket/find_booking.html", ctx)


def find_booking_results(request, token):
    try:
        data = signing.loads(token, salt=FIND_LINK_SALT, max_age=FIND_LINK_MAX_AGE)
        email, event_id = data["e"], data.get("ev")
    except signing.SignatureExpired:
        messages.error(request, "This link has expired. Ask for a new one below.")
        return redirect("find_booking")
    except (signing.BadSignature, KeyError, TypeError):
        messages.error(request, "This link is not valid. Ask for a new one below.")
        return redirect("find_booking")
    orders = _orders_for_events(PaymentOrder.objects.filter(email__iexact=email), event_id)
    orders = _heal(list(orders.order_by("-created_at")[:30]))
    return render(request, "ticket/find_booking.html", {
        "mode": "results", "orders": orders, "email": email,
        "event": Event.objects.filter(pk=event_id).first() if event_id else None})


@require_POST
def resend_tickets(request, public_id):
    order = _get_order(public_id)
    key = f"resent_{order.pk}"
    last = request.session.get(key, 0)
    now = timezone.now().timestamp()
    if now - last < 120:
        messages.info(request, "Tickets were just sent. Please check your inbox (and spam folder).")
    elif order.is_verified and send_tickets_email(order, list(order.tickets.filter(payment_status="PAID"))):
        request.session[key] = now
        messages.success(request, f"Tickets sent again to {order.email}.")
    else:
        messages.error(request, "We couldn't send the email right now. You can download your tickets below.")
    return redirect(order.get_absolute_url())


@login_required
@require_POST
def ticket_transfer(request, ticket_id):
    ticket = get_object_or_404(Ticket.objects.select_related("ticket_type__event", "order"), id=ticket_id)
    try:
        t = transfer_ticket(ticket, from_user=request.user, to_email=request.POST.get("email", ""))
    except OrderError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Ticket {t.display_number} was sent to {t.purchaser_email}. "
                                  f"Your copy of this ticket no longer works.")
    return redirect(ticket.order.get_absolute_url() if ticket.order_id else "bookings")


@login_required
def my_tickets(request):
    """Tickets other people transferred to this account."""
    tickets = (Ticket.objects.filter(user=request.user, transferred_at__isnull=False)
               .select_related("ticket_type__event").order_by("ticket_type__event__date"))
    return render(request, "ticket/account/my_tickets.html", {
        "ticket_data": [{"ticket": t, "qr_base64": _qr_b64(t)} for t in tickets], "tab": "my_tickets"})
