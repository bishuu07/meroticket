"""
Payment reconciliation: make sure every payment that reached our Khalti / FonePay account
results in tickets (or a clearly flagged refund case).

Used by:
  * the Khalti return URL and FonePay polling (normal path)
  * the order/payment pages when a customer comes back (self-healing)
  * `python manage.py reconcile_payments` (cron, every 5–10 minutes)
  * the "Check pending payments" button on the admin dashboard
"""

import logging
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from .models import FonepayQRRequest, PaymentLog, PaymentOrder
from .payments import GatewayError, fonepay_paid_amount, fonepay_status, khalti_lookup
from .services import finalize_order, flag_attention, log_payment, release_hold

logger = logging.getLogger("ticket")

KHALTI_PAID = {"Completed"}
KHALTI_PROCESSING = {"Pending"}
KHALTI_DEAD = {"Expired", "User canceled", "Refunded", "Partially Refunded", "Not found"}

# An unpaid order whose payment attempt is older than this is treated as abandoned
ABANDON_AFTER = timedelta(hours=2)


def _paisa(amount):
    return int((Decimal(amount) * 100).quantize(Decimal("1")))


def record_gateway_success(order, gateway, transaction_id, raw, paid_amount=None):
    """
    A gateway confirmed money for this order. Issue tickets exactly once, and flag anything that
    needs a refund (duplicate payment, wrong amount, event already over).
    Returns "issued" | "already" | "flagged" | "error".
    """
    order.refresh_from_db()
    log_payment(order, gateway, "confirmed", transaction_id, "paid", amount=paid_amount, payload=raw)

    if order.is_verified:
        if transaction_id and order.transaction_id and str(transaction_id) != str(order.transaction_id):
            flag_attention(order, f"DUPLICATE PAYMENT: order already paid (txn {order.transaction_id}) and "
                                  f"another {gateway} payment {transaction_id} of Rs. {paid_amount or order.amount_due} "
                                  f"was received. Refund the duplicate.")
            return "flagged"
        return "already"

    if paid_amount is not None and abs(Decimal(paid_amount) - Decimal(order.amount_due)) >= 1:
        flag_attention(order, f"AMOUNT MISMATCH: {gateway} received Rs. {paid_amount} but order total is "
                              f"Rs. {order.amount_due} (txn {transaction_id}). Tickets not issued - refund or fix.")
        return "flagged"

    events = order.events
    grace = timedelta(hours=6)
    if events and all((e.end_date or e.date) + grace < timezone.now() for e in events):
        PaymentOrder.objects.filter(pk=order.pk).update(
            status=PaymentOrder.STATUS_FAILED, transaction_id=str(transaction_id)[:100], payment_method=gateway,
            note="Paid but event already over - refund required")
        flag_attention(order, f"Payment {transaction_id} of Rs. {paid_amount or order.amount_due} confirmed by "
                              f"{gateway} only after the event ended (customer never got tickets). Refund required.")
        return "flagged"

    result, _ = finalize_order(order.pk, str(transaction_id or ""), raw, payment_method=gateway)
    order.refresh_from_db()
    return {"ok": "issued", "already": "already"}.get(result, "error")


def _khalti_pidxs(order):
    refs = set(PaymentLog.objects.filter(order=order, gateway="khalti", event="initiate")
               .values_list("reference", flat=True))
    if order.pidx:
        refs.add(order.pidx)
    return [r for r in refs if r]


def check_order_payment(order, *, force=False, apply=True):
    """
    Ask the gateways about every payment attempt of an unpaid order.
    Returns one of: "paid", "processing", "unpaid", "flagged", "error".
    With apply=False nothing is changed (used by --dry-run); returns "paid" if money was found.
    """
    if order.is_verified:
        return "paid"
    now = timezone.now()
    if not force and order.last_checked_at and now - order.last_checked_at < timedelta(seconds=15):
        return "processing" if order.has_gateway_attempt else "unpaid"
    if apply:
        PaymentOrder.objects.filter(pk=order.pk).update(last_checked_at=now)

    states = []
    # --- Khalti -----------------------------------------------------------
    for pidx in _khalti_pidxs(order):
        try:
            data = khalti_lookup(pidx)
        except GatewayError:
            states.append("error")
            continue
        status = data.get("status")
        if apply:
            log_payment(order, "khalti", "lookup", pidx, status, payload=data)
        if status in KHALTI_PAID:
            if not apply:
                return "paid"
            amount = Decimal(int(data.get("total_amount") or 0)) / 100
            res = record_gateway_success(order, "khalti", data.get("transaction_id") or pidx, data, paid_amount=amount)
            if res in ("issued", "already"):
                return "paid"
            return "flagged" if res == "flagged" else "error"
        states.append("processing" if status in KHALTI_PROCESSING else
                      "dead" if status in KHALTI_DEAD else "waiting")

    # --- FonePay ----------------------------------------------------------
    for req in FonepayQRRequest.objects.filter(payment_order=order).order_by("created_at"):
        try:
            status, data = fonepay_status(req.prn)
        except GatewayError:
            states.append("error")
            continue
        if apply:
            log_payment(order, "fonepay", "lookup", req.prn, status, payload=data)
        if status == "success":
            if not apply:
                return "paid"
            req.status = "success"
            req.raw_response = data
            req.save(update_fields=["status", "raw_response", "updated_at"])
            txn = data.get("fonepayTraceId") or data.get("fonepayBatchId") or data.get("uniqueId") or req.prn
            res = record_gateway_success(order, "fonepay", txn, data, paid_amount=fonepay_paid_amount(req, data))
            if res in ("issued", "already"):
                return "paid"
            return "flagged" if res == "flagged" else "error"
        if status == "failed" and apply and req.status != "failed":
            req.status = "failed"
            req.save(update_fields=["status", "updated_at"])
        states.append("dead" if status == "failed" else "waiting")

    if "processing" in states:
        return "processing"
    if "error" in states:
        return "error"
    if apply:
        _maybe_release(order, states)
    return "unpaid"


def _maybe_release(order, states):
    """Free the held seats of an order that clearly will not be paid."""
    order.refresh_from_db()
    if order.is_verified or not order.stock_held:
        return
    now = timezone.now()
    expired = order.hold_expires_at and order.hold_expires_at < now
    if not expired:
        return
    all_dead = states and all(s == "dead" for s in states)
    old = now - order.created_at > ABANDON_AFTER
    if not states or all_dead or old:
        release_hold(order)
        log_payment(order, order.payment_method, "hold_released", "", "released")


def release_unattempted_holds():
    """Cheap, no network: free seats of expired orders that never reached a payment gateway."""
    n = 0
    qs = PaymentOrder.objects.filter(is_verified=False, stock_held=True, hold_expires_at__lt=timezone.now(),
                                     pidx__isnull=True, fonepayqrrequest__isnull=True)
    for order in qs[:500]:
        if not PaymentLog.objects.filter(order=order, event="initiate").exists() and release_hold(order):
            n += 1
    return n


def reconcile(days=3, *, apply=True, limit=300, stdout=None):
    """Check all unpaid orders with a payment attempt from the last `days` days."""
    since = timezone.now() - timedelta(days=days)
    qs = (PaymentOrder.objects.filter(is_verified=False, status=PaymentOrder.STATUS_PENDING, created_at__gte=since)
          .filter(_attempt_q()).distinct().order_by("created_at"))
    summary = {"checked": 0, "paid": 0, "flagged": 0, "processing": 0, "unpaid": 0, "error": 0, "found": []}
    for order in qs[:limit]:
        summary["checked"] += 1
        state = check_order_payment(order, force=True, apply=apply)
        summary[state] = summary.get(state, 0) + 1
        if state in ("paid", "flagged"):
            summary["found"].append((order.purchase_order_id, order.name, order.phone, str(order.amount_due), state))
            if stdout:
                stdout.write(f"  {state.upper():8} {order.purchase_order_id}  {order.name}  {order.phone}  "
                             f"Rs. {order.amount_due}")
    if apply:
        summary["released"] = release_unattempted_holds()
    return summary


def _attempt_q():
    from django.db.models import Q
    return Q(pidx__isnull=False) & ~Q(pidx="") | Q(fonepayqrrequest__isnull=False) | Q(payment_logs__event="initiate")
