from os import environ

from django.core.exceptions import ImproperlyConfigured
from django.db.backends.signals import connection_created

from fortuna_303.business_time import sandbox_time
from fortuna_303.manual import (
    LOCAL_DB, development_mail, manual_origin, sandbox_buyer_emails, sandbox_credentials, verify_manual_connection,
)
from applications.vps.sandbox_config import sandbox_trading

from .base import *
from .secrets import local_postgres, read_secrets


_secret_file = BASE_DIR / "secret.json"
_values = read_secrets(_secret_file)
SECRET_KEY = _values.get("SECRET_KEY") if isinstance(_values, dict) else None
if (
    not isinstance(SECRET_KEY, str)
    or len(SECRET_KEY) < 50
    or len(set(SECRET_KEY)) < 5
    or SECRET_KEY.startswith("django-insecure-")
    or not SECRET_KEY.isascii()
    or not SECRET_KEY.isprintable()
    or " " in SECRET_KEY
):
    raise ImproperlyConfigured(
        "Completa SECRET_KEY en el secret.json local con una clave aleatoria y exclusiva del Sandbox "
        "de al menos 50 caracteres ASCII imprimibles, con al menos cinco distintos y sin espacios "
        "ni el prefijo django-insecure-."
    )

PAYMENT_RETURN_ORIGIN = manual_origin(environ.get("FORTUNA_MANUAL_ORIGIN", "http://127.0.0.1:8000"))
MANUAL_SANDBOX = True
PAYMENTS_LIVE_MODE = False
_paypal_mode = environ.get("FORTUNA_PAYPAL_MODE", "sandbox")
if _paypal_mode not in {"simulated", "sandbox"}:
    raise ImproperlyConfigured("FORTUNA_PAYPAL_MODE admite simulated o sandbox.")
SIMULATED_PAYPAL = _paypal_mode == "simulated"
PAYMENT_ENVIRONMENT = _paypal_mode
TRADING_BACKEND = "simulated"
SANDBOX_NOW = sandbox_time(environ.get("FORTUNA_SANDBOX_NOW", ""))
SANDBOX_TRADING_FAULT, SANDBOX_BALANCE = sandbox_trading(
    environ.get("FORTUNA_SANDBOX_TRADING_FAULT", ""), environ.get("FORTUNA_SANDBOX_BALANCE", "1000"),
)
WEEKLY_TRADING_CLOSE = environ.get("WEEKLY_TRADING_CLOSE", "15:00")
# The local database and Sandbox credentials already isolate payments.
# An explicit list remains available for restricted automated QA only.
SANDBOX_BUYER_EMAILS = (sandbox_buyer_emails(environ["FORTUNA_SANDBOX_BUYERS"])
                        if "FORTUNA_SANDBOX_BUYERS" in environ else None)
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
DEBUG = True
MIDDLEWARE = ["fortuna_303.manual.ManualSandboxMiddleware", *MIDDLEWARE]
DATABASES = {"default": local_postgres(_secret_file)}
DATABASES["default"].update(NAME=LOCAL_DB, HOST="127.0.0.1")
DATABASES["default"]["OPTIONS"].update(hostaddr="127.0.0.1", sslmode="disable", options="")
connection_created.connect(verify_manual_connection, dispatch_uid="fortuna_development_database")

FORTUNA_SECRETS = sandbox_credentials(_values)
_smtp_recipient = environ.get("FORTUNA_SMTP_RECIPIENT", _values.get("LOCAL_SMTP_RECIPIENT", ""))
MAILERS, MANUAL_SMTP_USER, MANUAL_SMTP_RECIPIENTS = development_mail(
    _values, environ.get("FORTUNA_EMAIL_MODE", "smtp" if _smtp_recipient else "console"), _smtp_recipient,
)
FORTUNA_SECRETS["EMAIL"] = MANUAL_SMTP_USER
RECAPTCHA_LOCAL_FALLBACK = SIMULATED_PAYPAL or not all(
    _values.get(f"RECAPTCHA_DEV_{name}_KEY") for name in ("PUBLIC", "PRIVATE")
)
SILENCED_SYSTEM_CHECKS = ["django_recaptcha.recaptcha_test_key_error"] if RECAPTCHA_LOCAL_FALLBACK else []
if not RECAPTCHA_LOCAL_FALLBACK:
    for _name in ("PUBLIC", "PRIVATE"):
        _key = _values[f"RECAPTCHA_DEV_{_name}_KEY"]
        if (not isinstance(_key, str) or len(_key) < 20 or not _key.isascii()
                or not all(char.isalnum() or char in "-_" for char in _key)
                or _key == _values.get(f"RECAPTCHA_{_name}_KEY")):
            raise ImproperlyConfigured(f"Se requiere RECAPTCHA_DEV_{_name}_KEY de un sitio local v3.")
        globals()[f"RECAPTCHA_{_name}_KEY"] = _key

del _values
