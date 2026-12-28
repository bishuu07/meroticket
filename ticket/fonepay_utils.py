# ticket/fonepay_utils.py
import hmac
import hashlib
from typing import Optional
import uuid

def generate_hmac_sha512(secret_key: str, message: str) -> str:
    """
    HMAC-SHA512 hex uppercase (Fonepay expects hex string - sample code uses uppercase hex).
    Message MUST be raw string with commas separating fields and NOT URL-encoded.
    """
    if isinstance(secret_key, str):
        key = secret_key.encode("utf-8")
    else:
        key = secret_key
    msg = message.encode("utf-8")
    mac = hmac.new(key, msg, hashlib.sha512).hexdigest().upper()
    return mac

def make_prn() -> str:
    """Return a unique PRN (product reference number).

    FonePay's dynamic QR request allows a PRN of at most 20 characters
    (the status check allows 50, but the QR request is the stricter one).
    """
    return uuid.uuid4().hex[:20]


def clean_remark(value: str, fallback: str = "MeroTicket") -> str:
    """FonePay remarks1/remarks2: alphanumeric ("AN"), 1-25 characters."""
    cleaned = " ".join("".join(c if c.isalnum() else " " for c in (value or "")).split())
    return (cleaned or fallback)[:25].strip() or fallback
