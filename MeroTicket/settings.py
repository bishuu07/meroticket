"""
Django settings for MeroTicket.

Secrets and environment-specific values are read from environment variables,
optionally loaded from a `.env` file next to manage.py (see `.env.example`).
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Minimal .env loader (no extra dependency). Real env vars take precedence.
# ---------------------------------------------------------------------------
def _load_env_file(path):
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_env_file(BASE_DIR / ".env")


def env(key, default=None):
    return os.environ.get(key, default)


def env_bool(key, default=False):
    value = os.environ.get(key)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def env_list(key, default=""):
    return [v.strip() for v in env(key, default).split(",") if v.strip()]


# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------
DEBUG = env_bool("DJANGO_DEBUG", False)
SECRET_KEY = env("DJANGO_SECRET_KEY", "")
# SECRET_KEY signs sessions, password-reset and email-confirmation links. A missing or
# placeholder key in production would let anyone forge them, so refuse to start.
if not SECRET_KEY or SECRET_KEY == "change-me" or SECRET_KEY.startswith("django-insecure"):
    if not DEBUG:
        from django.core.exceptions import ImproperlyConfigured
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY is missing or is a placeholder. Set a long random value in .env, e.g. from: "
            "python -c \"import secrets; print(secrets.token_urlsafe(50))\""
        )
    SECRET_KEY = SECRET_KEY or "django-insecure-dev-only-change-me"  # local development only

ALLOWED_HOSTS = env_list(
    "DJANGO_ALLOWED_HOSTS",
    "localhost,127.0.0.1,meroticket.org,www.meroticket.org",
)
CSRF_TRUSTED_ORIGINS = env_list(
    "DJANGO_CSRF_TRUSTED_ORIGINS",
    "https://meroticket.org,https://www.meroticket.org",
)
# Behind an HTTPS proxy/tunnel (ngrok, Render, nginx): trust its X-Forwarded-Proto so links
# built by Django (e.g. the Google sign-in return address) use https://.
if env_bool("DJANGO_BEHIND_PROXY", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "ticket",
    "widget_tweaks",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "ticket.middleware.IdleSessionMiddleware",  # every login follows SESSION_IDLE_MINUTES
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "MeroTicket.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "ticket.context_processors.site_context",
            ],
        },
    },
]

WSGI_APPLICATION = "MeroTicket.wsgi.application"


# ---------------------------------------------------------------------------
# Database: SQLite by default; PostgreSQL when POSTGRES_DB is set.
# ---------------------------------------------------------------------------
if env("POSTGRES_DB"):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": env("POSTGRES_DB"),
            "USER": env("POSTGRES_USER", ""),
            "PASSWORD": env("POSTGRES_PASSWORD", ""),
            "HOST": env("POSTGRES_HOST", "localhost"),
            "PORT": env("POSTGRES_PORT", "5432"),
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
            # Concurrent checkouts: wait for the write lock instead of failing with
            # "database is locked"; WAL lets pages keep reading while a payment is written.
            "OPTIONS": {
                "timeout": 20,
                "transaction_mode": "IMMEDIATE",
                "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;",
            },
        }
    }


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

AUTHENTICATION_BACKENDS = [
    "ticket.backends.EmailOrUsernameBackend",
]

LOGIN_URL = "login"

# Sign in with Google (button is hidden until both are set)
GOOGLE_CLIENT_ID = env("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = env("GOOGLE_CLIENT_SECRET", "")
LOGIN_REDIRECT_URL = "post_login"

# Inactivity logout: a session ends this many minutes after the user's last activity.
# Every request resets the timer (SESSION_SAVE_EVERY_REQUEST); app.js also pings the server
# while the user is typing/tapping, warns 1 minute before, and keeps the ticket scanner signed in.
SESSION_IDLE_MINUTES = int(env("SESSION_IDLE_MINUTES", "8"))
SESSION_COOKIE_AGE = SESSION_IDLE_MINUTES * 60
SESSION_SAVE_EVERY_REQUEST = True
LOGOUT_REDIRECT_URL = "home"


# ---------------------------------------------------------------------------
# I18N
# ---------------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Kathmandu"
USE_I18N = True
USE_TZ = True


# ---------------------------------------------------------------------------
# Static & media
# On the production server the original absolute paths are kept so existing
# uploads keep working; locally everything lives inside the project folder.
# ---------------------------------------------------------------------------
_LEGACY_ROOT = Path("/home/merotic1/meroticket/MeroTicket")
if os.name == "nt":  # never treat a Windows dev machine as the production server
    _LEGACY_ROOT = Path("/nonexistent-legacy-root")

STATIC_URL = "/static/"
STATIC_ROOT = Path(env("STATIC_ROOT", _LEGACY_ROOT / "staticfiles" if _LEGACY_ROOT.exists() else BASE_DIR / "staticfiles"))

MEDIA_URL = "/media/"
MEDIA_ROOT = Path(env("MEDIA_ROOT", _LEGACY_ROOT / "media" if _LEGACY_ROOT.exists() else BASE_DIR / "media"))

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------
KHALTI_SECRET_KEY = env("KHALTI_SECRET_KEY", "")
KHALTI_INITIATE_URL = env("KHALTI_INITIATE_URL", "https://dev.khalti.com/api/v2/epayment/initiate/")
KHALTI_VERIFY_URL = env("KHALTI_VERIFY_URL", "https://dev.khalti.com/api/v2/epayment/lookup/")

FONEPAY_MERCHANT_CODE = env("FONEPAY_MERCHANT_CODE", "")
FONEPAY_SECRET_KEY = env("FONEPAY_SECRET_KEY", "")
FONEPAY_USERNAME = env("FONEPAY_USERNAME", "")
FONEPAY_PASSWORD = env("FONEPAY_PASSWORD", "")
FONEPAY_API_BASE = env("FONEPAY_API_BASE", "https://dev-merchantapi.fonepay.com/api")
# "v1" = legacy dynamic QR (HMAC). "v2" = Checkout Intent Flow: QR on desktop + bank-app deep links on mobile.
FONEPAY_API_VERSION = env("FONEPAY_API_VERSION", "v1")
FONEPAY_TERMINAL_ID = env("FONEPAY_TERMINAL_ID", "")            # 16-digit terminal / fonepay PAN (v2)
FONEPAY_PRIVATE_KEY = env("FONEPAY_PRIVATE_KEY", "")            # RSA private key, PEM or bare Base64 (v2)
FONEPAY_PRIVATE_KEY_FILE = env("FONEPAY_PRIVATE_KEY_FILE", "")  # ...or a path to the PEM file
FONEPAY_V2_PAYMENT_MODE = env("FONEPAY_V2_PAYMENT_MODE", "QR")  # paymentMode sent to generate-intent-qr
FONEPAY_TOKEN_TTL = int(env("FONEPAY_TOKEN_TTL", "1500"))        # seconds to reuse the login token

# Platform commission (percent) charged to organizers unless overridden per organizer
DEFAULT_COMMISSION_PERCENT = float(env("DEFAULT_COMMISSION_PERCENT", "10"))


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
if EMAIL_HOST_USER:
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
else:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
EMAIL_HOST = env("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(env("EMAIL_PORT", "587"))
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
# A slow/blocked SMTP server must not hang the page a customer lands on after paying
EMAIL_TIMEOUT = int(env("EMAIL_TIMEOUT", "15"))
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER or "noreply@meroticket.org")

# Public address used in links inside organizer emails
SITE_URL = env("SITE_URL", "https://meroticket.org")
# Email the organizer when a ticket type or price phase is down to this many seats
SEAT_ALERT_THRESHOLD = int(env("SEAT_ALERT_THRESHOLD", "10"))


# ---------------------------------------------------------------------------
# Security hardening for production
# ---------------------------------------------------------------------------
if not DEBUG:
    SESSION_COOKIE_SECURE = env_bool("SECURE_COOKIES", True)
    CSRF_COOKIE_SECURE = env_bool("SECURE_COOKIES", True)
    # Prefer cPanel > Domains > "Force HTTPS Redirect". Turn these on only once HTTPS works everywhere.
    SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", False)
    SECURE_HSTS_SECONDS = int(env("SECURE_HSTS_SECONDS", "0"))


# ---------------------------------------------------------------------------
# Logging (secrets are never logged)
# ---------------------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "detailed": {
            "format": "[{levelname}] {asctime} {name} {module}:{lineno} - {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "detailed"},
    },
    "loggers": {
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "ticket": {"handlers": ["console"], "level": "DEBUG" if DEBUG else "INFO", "propagate": False},
    },
}
