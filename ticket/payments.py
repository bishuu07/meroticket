"""Khalti and FonePay gateway helpers."""

import logging
from decimal import Decimal

import requests
from django.conf import settings
from django.urls import reverse

from . import fonepay_v2
from .fonepay_utils import clean_remark, generate_hmac_sha512, make_prn
from .models import FonepayQRRequest

logger = logging.getLogger("ticket")


class GatewayError(Exception):
    pass


def _paisa(amount):
    return int((Decimal(amount) * 100).quantize(Decimal("1")))


# ---------------------------------------------------------------------------
# Khalti ePayment v2
# ---------------------------------------------------------------------------
def khalti_initiate(request, order):
    payload = {
        "return_url": request.build_absolute_uri(reverse("khalti_callback")),
        "website_url": request.build_absolute_uri("/"),
        "amount": _paisa(order.amount_due),
        "purchase_order_id": order.purchase_order_id,
        "purchase_order_name": ", ".join(e.name for e in order.events)[:100] or "MeroTicket booking",
        "customer_info": {"name": order.name, "phone": order.phone, "email": order.email},
    }
    headers = {"Authorization": f"Key {settings.KHALTI_SECRET_KEY}", "Content-Type": "application/json"}
    try:
        resp = requests.post(settings.KHALTI_INITIATE_URL, json=payload, headers=headers, timeout=20)
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.exception("Khalti initiate failed")
        raise GatewayError("Could not contact Khalti. Please try again.") from exc
    if resp.status_code != 200 or not data.get("payment_url"):
        logger.error("Khalti initiate error for %s: %s", order.purchase_order_id, data)
        raise GatewayError(data.get("detail") or "Khalti rejected the payment request.")
    order.pidx = data.get("pidx")
    order.payment_method = "khalti"
    order.raw_response = data
    order.save(update_fields=["pidx", "payment_method", "raw_response"])
    return data["payment_url"]


def khalti_lookup(pidx):
    headers = {"Authorization": f"Key {settings.KHALTI_SECRET_KEY}", "Content-Type": "application/json"}
    try:
        resp = requests.post(settings.KHALTI_VERIFY_URL, json={"pidx": pidx}, headers=headers, timeout=20)
        if resp.status_code in (400, 404):
            # Unknown/expired payment link: no money can have been taken through it
            try:
                body = resp.json()
            except ValueError:
                body = {"raw": resp.text[:300]}
            return {"status": "Not found", "pidx": pidx, **(body if isinstance(body, dict) else {})}
        resp.raise_for_status()
        return resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Khalti lookup failed for %s: %s", pidx, exc)
        raise GatewayError("Could not verify the payment with Khalti.") from exc


def khalti_amount_matches(order, lookup):
    try:
        return int(lookup.get("total_amount")) == _paisa(order.amount_due)
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# FonePay dynamic QR
# ---------------------------------------------------------------------------
def fonepay_is_v2():
    return str(getattr(settings, "FONEPAY_API_VERSION", "v1")).lower() == "v2"


def fonepay_create_qr(order):
    """Create a FonePay payment for the order (v2 intent QR or legacy v1 dynamic QR)."""
    if fonepay_is_v2():
        return _fonepay_create_qr_v2(order)
    return _fonepay_create_qr_v1(order)


def _fonepay_create_qr_v2(order):
    prn = make_prn()   # 20 hex chars: alphanumeric, <= 30, unique -> valid referenceLabel
    amount = Decimal(order.amount_due).quantize(Decimal("0.01"))
    try:
        data = fonepay_v2.generate_intent_qr(amount=amount, bill_id=order.purchase_order_id, reference_label=prn)
    except fonepay_v2.FonepayV2Error as exc:
        logger.error("FonePay v2 QR failed for %s: %s", order.purchase_order_id, exc)
        raise GatewayError("FonePay is temporarily unavailable. Please pay with Khalti instead, "
                           "or try again in a few minutes.") from exc
    names = [e.name for e in order.events]
    req = FonepayQRRequest.objects.create(
        prn=prn, payment_order=order, amount=amount,
        remarks1=clean_remark(names[0] if names else "MeroTicket"), remarks2=order.purchase_order_id[:50],
        raw_response=data, merchant_code=settings.FONEPAY_TERMINAL_ID,
        qr_message=data.get("qrMessage") or data.get("qrString"),
        websocket_url=data.get("websocketId") or data.get("thirdpartyQrWebSocketUrl"),
    )
    order.payment_method = "fonepay"
    order.fonepay_request = req
    order.save(update_fields=["payment_method", "fonepay_request"])
    return req


def fonepay_banks():
    """Banks for the "Pay with your bank app" list. Empty when unavailable (the QR still works)."""
    if not fonepay_is_v2():
        return []
    try:
        return fonepay_v2.bank_list()
    except fonepay_v2.FonepayV2Error as exc:
        logger.warning("FonePay bank list unavailable: %s", exc)
        return []


def fonepay_paid_amount(req, data):
    """Amount FonePay says was paid (v2 reports it); falls back to what we asked for."""
    for key in ("totalTransactionAmount", "requestedAmount"):
        value = data.get(key)
        if value not in (None, ""):
            try:
                return Decimal(str(value))
            except ArithmeticError:
                pass
    return req.amount


def _fonepay_create_qr_v1(order):
    names = [e.name for e in order.events]
    remarks1 = clean_remark(names[0] if names else "MeroTicket")
    remarks2 = clean_remark(order.purchase_order_id, fallback="Order")
    amount_str = str(int(Decimal(order.amount_due).quantize(Decimal("1"))))
    prn = make_prn()
    dv = generate_hmac_sha512(
        settings.FONEPAY_SECRET_KEY,
        f"{amount_str},{prn},{settings.FONEPAY_MERCHANT_CODE},{remarks1},{remarks2}",
    )
    payload = {
        "amount": amount_str,
        "remarks1": remarks1,
        "remarks2": remarks2,
        "prn": prn,
        "merchantCode": settings.FONEPAY_MERCHANT_CODE,
        "dataValidation": dv,
        "username": settings.FONEPAY_USERNAME,
        "password": settings.FONEPAY_PASSWORD,
    }
    url = f"{settings.FONEPAY_API_BASE}/merchant/merchantDetailsForThirdParty/thirdPartyDynamicQrDownload"
    try:
        resp = requests.post(url, json=payload, timeout=20)
        if resp.status_code >= 400:
            # FonePay explains rejections in the body (e.g. 406 "Data Validation Failed")
            logger.error("FonePay QR HTTP %s for %s: %s", resp.status_code,
                         order.purchase_order_id, resp.text[:500])
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.exception("FonePay QR request failed for %s", order.purchase_order_id)
        raise GatewayError("Could not contact FonePay. Please try again.") from exc
    if not data.get("qrMessage"):
        # Real reason (e.g. INVALID USERNAME OR PASSWORD) goes to the log, not to the customer
        logger.error("FonePay QR error for %s: %s", order.purchase_order_id, data)
        raise GatewayError("FonePay is temporarily unavailable. Please pay with Khalti instead, "
                           "or try again in a few minutes.")

    req = FonepayQRRequest.objects.create(
        prn=prn, payment_order=order, amount=Decimal(amount_str),
        remarks1=remarks1, remarks2=remarks2, raw_response=data,
        merchant_code=settings.FONEPAY_MERCHANT_CODE,
        qr_message=data.get("qrMessage"),
        websocket_url=data.get("thirdpartyQrWebSocketUrl"),
    )
    order.payment_method = "fonepay"
    order.fonepay_request = req
    order.save(update_fields=["payment_method", "fonepay_request"])
    return req


def fonepay_status(prn):
    """Returns (status, data). status: success | pending | failed | unknown."""
    if fonepay_is_v2():
        try:
            data = fonepay_v2.payment_status(prn)
        except fonepay_v2.FonepayV2Error as exc:
            logger.warning("FonePay v2 status check failed for %s: %s", prn, exc)
            raise GatewayError("Could not check FonePay status.") from exc
        status = (data.get("paymentStatus") or "").lower()
        return status or "unknown", data
    dv = generate_hmac_sha512(settings.FONEPAY_SECRET_KEY, f"{prn},{settings.FONEPAY_MERCHANT_CODE}")
    payload = {
        "prn": prn,
        "merchantCode": settings.FONEPAY_MERCHANT_CODE,
        "dataValidation": dv,
        "username": settings.FONEPAY_USERNAME,
        "password": settings.FONEPAY_PASSWORD,
    }
    url = f"{settings.FONEPAY_API_BASE}/merchant/merchantDetailsForThirdParty/thirdPartyDynamicQrGetStatus"
    try:
        resp = requests.post(url, json=payload, timeout=20)
        if resp.status_code in (401, 403):
            logger.error("FonePay REJECTED our credentials (HTTP %s) while checking %s. Payments cannot be "
                         "confirmed until FONEPAY_USERNAME/PASSWORD/SECRET or the server IP whitelist is fixed.",
                         resp.status_code, prn)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("FonePay status check failed for %s: %s", prn, exc)
        raise GatewayError("Could not check FonePay status.") from exc
    status = (data.get("paymentStatus") or data.get("payment_status") or "").lower()
    return status or "unknown", data
