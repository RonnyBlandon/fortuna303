from os import environ

from django.core.exceptions import ImproperlyConfigured
from django.db.backends.signals import connection_created

from .base import *
from .production_database import production_database, production_secrets, verify_production_connection


FORTUNA_SECRETS = production_secrets(BASE_DIR)
SECRET_KEY = FORTUNA_SECRETS["SECRET_KEY"]
MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "OPTIONS": {
            "host": "smtp.gmail.com", "port": 587, "use_tls": True,
            "username": FORTUNA_SECRETS["EMAIL"], "password": FORTUNA_SECRETS["PASS_EMAIL"], "timeout": 10,
        },
    },
}
RECAPTCHA_PUBLIC_KEY = FORTUNA_SECRETS["RECAPTCHA_PUBLIC_KEY"]
RECAPTCHA_PRIVATE_KEY = FORTUNA_SECRETS["RECAPTCHA_PRIVATE_KEY"]

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = False

# HTTPS settings
SECURE_SSL_REDIRECT = True
# Opt-in only for a trusted HTTPS reverse proxy that overwrites this header, with Granian bound to loopback.
_proxy_https = environ.get("FORTUNA_TRUST_PROXY_HTTPS", "0")
if _proxy_https not in {"0", "1"}:
    raise ImproperlyConfigured("FORTUNA_TRUST_PROXY_HTTPS admite 0 o 1.")
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https") if _proxy_https == "1" else None
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

# HSTS settings
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True

ALLOWED_HOSTS = ['fortuna303.com']

# Database
# https://docs.djangoproject.com/en/4.0/ref/settings/#databases

DATABASES = {"default": production_database(FORTUNA_SECRETS)}
PRODUCTION_DATABASE_IDENTITY = tuple(DATABASES["default"][key] for key in ("NAME", "HOST", "PORT", "USER"))
connection_created.connect(verify_production_connection, dispatch_uid="fortuna_production_database")

PAYMENTS_LIVE_MODE = True
PAYMENT_ENVIRONMENT = "live"
WEEKLY_TRADING_CLOSE = environ.get("WEEKLY_TRADING_CLOSE")
TRADING_BACKEND = "live"
