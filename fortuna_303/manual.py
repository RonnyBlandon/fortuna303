import re
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.mail.backends.smtp import EmailBackend
from django.core.validators import validate_email
from django.db import OperationalError, connections
from django.http import HttpResponseForbidden


LOCAL_DB = "fortuna_local"


def manual_origin(value):
    if not isinstance(value, str) or not re.fullmatch(r"http://(?:localhost|127\.0\.0\.1):[1-9][0-9]{0,4}", value):
        raise ImproperlyConfigured("FORTUNA_MANUAL_ORIGIN requiere http://localhost:<puerto> o http://127.0.0.1:<puerto>.")
    try:
        urlsplit(value).port
    except ValueError:
        raise ImproperlyConfigured("El puerto de FORTUNA_MANUAL_ORIGIN es inválido.") from None
    return value


def sandbox_buyer_emails(value):
    emails = frozenset(email.strip().casefold() for email in value.split(",") if email.strip())
    try:
        for email in emails:
            if len(email) > 60:
                raise ValidationError("Dirección demasiado larga.")
            validate_email(email)
    except ValidationError:
        raise ImproperlyConfigured("FORTUNA_SANDBOX_BUYERS requiere direcciones de cuenta válidas.") from None
    return emails


def development_mail(values, mode, recipient):
    console = {"BACKEND": "django.core.mail.backends.console.EmailBackend"}
    if mode == "console":
        return {"default": console}, "fortuna@example.invalid", frozenset()
    if mode != "smtp":
        raise ImproperlyConfigured("FORTUNA_EMAIL_MODE admite console o smtp.")

    recipient = recipient.strip()
    try:
        if not recipient.isascii() or len(recipient) > 60 or "," in recipient:
            raise ValidationError("Se requiere una dirección SMTP individual.")
        validate_email(recipient)
    except ValidationError:
        raise ImproperlyConfigured("FORTUNA_SMTP_RECIPIENT requiere un único correo autorizado.") from None

    sender, password = values.get("EMAIL"), values.get("PASS_EMAIL")
    try:
        if not isinstance(sender, str) or not sender.isascii():
            raise ValidationError("Se requiere un remitente SMTP.")
        validate_email(sender)
    except ValidationError:
        raise ImproperlyConfigured("Completa EMAIL en secret.json para habilitar SMTP local.") from None
    if not isinstance(password, str) or not password.strip():
        raise ImproperlyConfigured("Completa PASS_EMAIL en secret.json para habilitar SMTP local.")

    smtp = {
        "BACKEND": "fortuna_303.manual.RestrictedSMTPBackend",
        "OPTIONS": {
            "host": "smtp.gmail.com", "port": 587, "use_tls": True,
            "username": sender, "password": password, "timeout": 10,
        },
    }
    return {"default": smtp, "local_console": console}, sender, frozenset({recipient.lower()})


def sandbox_credentials(values):
    specs = {
        "CLIENT_ID": r"[A-Za-z0-9_-]{20,}",
        "CLIENT_SECRET": r"[A-Za-z0-9_-]{20,}",
        "MERCHANT_ID": r"[2-9A-HJ-NP-Z]{13}",
        "WEBHOOK_ID": r"[A-Z0-9]{10,}",
    }
    result = {}
    for suffix, pattern in specs.items():
        source = f"PAYPAL_SANDBOX_{suffix}"
        live = "PAYPAL_WEBHOOK_ID" if suffix == "WEBHOOK_ID" else f"PAYPAL_LIVE_{suffix}"
        target = "PAYPAL_WEBHOOK_ID" if suffix == "WEBHOOK_ID" else source
        value = values.get(source)
        if not value:
            result[target] = ""
        elif not isinstance(value, str) or not re.fullmatch(pattern, value) or value == values.get(live):
            raise ImproperlyConfigured(f"Formato o procedencia de prueba inválidos para {source}.")
        else:
            result[target] = value
    return result


def verify_manual_connection(sender, connection, **kwargs):
    try:
        check_manual_identity(connection)
    except Exception:
        connection.close()
        raise


def check_manual_identity(connection):
    config = connection.settings_dict
    options = config["OPTIONS"]
    if (
        connection.alias != "default" or connection.vendor != "postgresql"
        or config["NAME"] != LOCAL_DB or config["HOST"] != "127.0.0.1" or str(config["PORT"]) != "5432"
        or options.get("hostaddr") != "127.0.0.1" or settings.PAYMENTS_LIVE_MODE
    ):
        raise ImproperlyConfigured("Sandbox requiere exclusivamente fortuna_local en 127.0.0.1:5432.")
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT current_database(), host(inet_server_addr()), host(inet_client_addr()), inet_server_port(),
                   current_setting('server_version_num')::integer, current_user, session_user,
                   pg_get_userbyid(datdba), pg_is_in_recovery()
              FROM pg_database WHERE datname = current_database()
        """)
        user = config["USER"]
        expected = (LOCAL_DB, "127.0.0.1", "127.0.0.1", 5432, 180007, user, user, user, False)
        if cursor.fetchone() != expected:
            raise ImproperlyConfigured("La identidad, versión o propiedad de fortuna_local no coincide.")


def ensure_manual_database():
    if not settings.MANUAL_SANDBOX:
        raise ImproperlyConfigured("Selecciona explícitamente el perfil development.")
    connection = connections["default"]
    try:
        connection.ensure_connection()
    except OperationalError:
        raise ImproperlyConfigured(
            "No se pudo abrir fortuna_local en 127.0.0.1:5432. Compruebe su creación en pgAdmin, "
            "el servidor y las credenciales locales."
        ) from None
    finally:
        connection.close()


class ManualSandboxMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        ensure_manual_database()

    def __call__(self, request):
        local_addresses = {"127.0.0.1", "::1"}
        if (request.META.get("REMOTE_ADDR") not in local_addresses
                or urlsplit("//" + request.get_host()).hostname not in {"localhost", *local_addresses}):
            return HttpResponseForbidden("Abre el Sandbox en el origen local configurado.")
        request.fortuna_local = True
        request.local_captcha = settings.RECAPTCHA_LOCAL_FALLBACK
        request.local_smtp = bool(settings.MANUAL_SMTP_RECIPIENTS)
        return self.get_response(request)


class RestrictedSMTPBackend(EmailBackend):
    def send_messages(self, email_messages):
        allowed = settings.MANUAL_SMTP_RECIPIENTS
        def permitted(mail):
            if (mail.from_email != settings.MANUAL_SMTP_USER or not mail.recipients() or
                    any(name.casefold() in {"to", "cc", "bcc", "resent-to", "resent-cc", "resent-bcc"}
                        for name in mail.extra_headers)):
                return False
            source = getattr(mail, "local_payment_admin_buyer", None)
            subscription_source = getattr(mail, "local_subscription_admin_buyer", None)
            if source is not None and subscription_source is not None:
                return False
            if source is None:
                source = subscription_source
            if source is not None:
                return (settings.MANUAL_SANDBOX and settings.PAYMENT_ENVIRONMENT == "sandbox"
                        and source in allowed and mail.to == [settings.MANUAL_SMTP_USER]
                        and not mail.cc and not mail.bcc)
            return all(recipient.isascii() and recipient.lower() in allowed for recipient in mail.recipients())
        messages = [mail for mail in (email_messages or ()) if permitted(mail)]
        return super().send_messages(messages) if messages else 0


class LocalCaptchaFormMixin:
    """Use the normal form on loopback if local reCAPTCHA keys are absent."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if settings.MANUAL_SANDBOX and settings.RECAPTCHA_LOCAL_FALLBACK:
            self.fields.pop("captcha", None)
