"""
FonePay "Checkout Intent Flow" v2 client (spec: Web Checkout Intent Flow For Merchant v1.9).

One QR payload serves both payment styles:
  * desktop  -> shown as a QR code the customer scans with their phone
  * mobile   -> passed to the customer's bank app through a deep link (bank list API)

Every call carries:
  Content-Type: application/json
  signature:    Base64(RSA-SHA256(request body, merchant private key))
  Authorization: Bearer <token from the login API>
"""

import base64
import json
import logging
from decimal import Decimal

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger("ticket")

TOKEN_CACHE_KEY = "fonepay_v2_token"
BANKS_CACHE_KEY = "fonepay_v2_banks"
TIMEOUT = 20


class FonepayV2Error(Exception):
    pass


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------
def _load_private_key():
    from cryptography.hazmat.primitives import serialization

    raw = settings.FONEPAY_PRIVATE_KEY or ""
    if not raw and settings.FONEPAY_PRIVATE_KEY_FILE:
        try:
            with open(settings.FONEPAY_PRIVATE_KEY_FILE, "rb") as fh:
                raw = fh.read().decode("utf-8")
        except OSError as exc:
            logger.error("FonePay private key file unreadable: %s", exc)
            raise FonepayV2Error("FonePay private key file could not be read.") from exc
    raw = raw.strip().replace("\\n", "\n")
    if not raw:
        raise FonepayV2Error("FONEPAY_PRIVATE_KEY / FONEPAY_PRIVATE_KEY_FILE is not set.")
    if "PUBLIC KEY-----" in raw:
        # Spec 9.2: sign with YOUR private key; FonePay's public key cannot sign.
        logger.error("FONEPAY_PRIVATE_KEY(_FILE) points at a PUBLIC key; it must be your own private key.")
        raise FonepayV2Error("FonePay signing key is a public key, not your private key.")
    try:
        if "-----BEGIN" in raw:
            return serialization.load_pem_private_key(raw.encode(), password=None)
        # Bare Base64 PKCS#8 body, as in the FonePay sample ("MIIEv...")
        return serialization.load_der_private_key(base64.b64decode("".join(raw.split())), password=None)
    except (ValueError, TypeError) as exc:
        logger.error("FonePay private key could not be loaded: %s", exc)
        raise FonepayV2Error("FonePay private key could not be loaded.") from exc


def sign(body: str) -> str:
    """RSA signature of the exact request body, Base64 encoded (spec 9.2)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    key = _load_private_key()
    signature = key.sign(body.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(signature).decode("ascii")


def _dumps(payload) -> str:
    # The signed string must be byte-for-byte the body we send.
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _url(path: str) -> str:
    return f"{settings.FONEPAY_API_BASE.rstrip('/')}/{path.lstrip('/')}"


# ---------------------------------------------------------------------------
# Login (spec 9.1)
# ---------------------------------------------------------------------------
def _login() -> str:
    username, password = settings.FONEPAY_USERNAME, settings.FONEPAY_PASSWORD
    body = _dumps({"username": username, "password": password})
    basic = base64.b64encode(f"{username}:{password}".encode()).decode()
    try:
        resp = requests.post(
            # Spec v1.10 / FonePay Postman collection: login moved next to the other v2 endpoints
            # (the old merchant/merchantDetailsForThirdParty/v2/login path is rejected).
            _url("merchant/third-party/v2/login"),
            data=body.encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Basic {basic}",
                     "signature": sign(body)},
            timeout=TIMEOUT,
        )
        if resp.status_code >= 400:
            logger.error("FonePay v2 login HTTP %s: %s", resp.status_code, resp.text[:500])
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise FonepayV2Error("FonePay login failed.") from exc
    token = (data.get("accessToken") or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        logger.error("FonePay v2 login returned no token: %s", data)
        raise FonepayV2Error("FonePay login returned no token.")
    cache.set(TOKEN_CACHE_KEY, token, settings.FONEPAY_TOKEN_TTL)
    return token


def _token(force=False) -> str:
    token = None if force else cache.get(TOKEN_CACHE_KEY)
    return token or _login()


def _call(method, path, payload=None, extra_headers=None):
    """Signed + authorised call. Logs in again once if the token was rejected."""
    body = _dumps(payload) if payload is not None else ""
    for attempt in (1, 2):
        headers = {"Content-Type": "application/json", "signature": sign(body),
                   "Authorization": f"Bearer {_token(force=attempt == 2)}", **(extra_headers or {})}
        try:
            resp = requests.request(method, _url(path), data=body.encode("utf-8") if body else None,
                                    headers=headers, timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise FonepayV2Error(f"Could not reach FonePay ({path}).") from exc
        if resp.status_code == 401 and attempt == 1:
            cache.delete(TOKEN_CACHE_KEY)
            continue
        break
    try:
        data = resp.json()
    except ValueError:
        data = {"raw": resp.text[:500]}
    if resp.status_code >= 400:
        logger.error("FonePay v2 %s HTTP %s: %s", path, resp.status_code, str(data)[:500])
        err = FonepayV2Error(f"FonePay returned HTTP {resp.status_code}.")
        err.status_code, err.data = resp.status_code, data
        raise err
    return data


# ---------------------------------------------------------------------------
# Bank list (spec 9.3)
# ---------------------------------------------------------------------------
def bank_list(mobile_no: str = ""):
    """Banks that support intent checkout: [{bankName, bankCode, bankIcon, packageName, intentScheme}]."""
    cached = cache.get(BANKS_CACHE_KEY)
    if cached is not None and not mobile_no:
        return cached
    headers = {"paymentMode": "INTENT"}
    if mobile_no:
        headers["mobileNo"] = mobile_no
    data = _call("GET", "merchant/third-party/v2/banks/list", extra_headers=headers)
    banks = [b for b in (data.get("bankDetails") or []) if b.get("intentScheme")]
    if not mobile_no:
        cache.set(BANKS_CACHE_KEY, banks, 600)
    return banks


# ---------------------------------------------------------------------------
# Intent QR (spec 9.4)
# ---------------------------------------------------------------------------
def generate_intent_qr(*, amount: Decimal, bill_id: str, reference_label: str) -> dict:
    amount = Decimal(amount).quantize(Decimal("0.01"))
    if not (Decimal("1") <= amount <= Decimal("9999999")):
        raise FonepayV2Error("Amount must be between Rs. 1 and Rs. 9,999,999 for FonePay.")
    payload = {
        "amount": float(amount),
        "billId": bill_id,
        "terminalId": settings.FONEPAY_TERMINAL_ID,
        "paymentMode": settings.FONEPAY_V2_PAYMENT_MODE,
        "referenceLabel": reference_label,
        "qrType": "INTENT_QR",
    }
    data = _call("POST", "merchant/third-party/v2/generate-intent-qr", payload)
    if not (data.get("qrMessage") or data.get("qrString")):
        logger.error("FonePay v2 intent QR without payload: %s", data)
        raise FonepayV2Error("FonePay returned no QR.")
    return data


# ---------------------------------------------------------------------------
# Status (spec 9.6)
# ---------------------------------------------------------------------------
def payment_status(reference_label: str) -> dict:
    return _call("POST", "merchant/third-party/v2/thirdPartyDynamicQrGetStatus",
                 {"terminalId": settings.FONEPAY_TERMINAL_ID, "referenceLabel": reference_label})
