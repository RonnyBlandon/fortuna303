from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import models

from .protocol import InvalidPayment


class PaymentEnvironment(models.TextChoices):
    UNKNOWN = "unknown", "Desconocido"
    SANDBOX = "sandbox", "Sandbox"
    LIVE = "live", "Live"
    SIMULATED = "simulated", "Simulado"


def payment_environment():
    try:
        environment = PaymentEnvironment(settings.PAYMENT_ENVIRONMENT)
    except ValueError:
        raise ImproperlyConfigured("El entorno financiero configurado no es válido.") from None
    if settings.SIMULATED_PAYPAL and (
        not settings.MANUAL_SANDBOX or settings.PAYMENTS_LIVE_MODE or environment != PaymentEnvironment.SIMULATED
    ):
        raise ImproperlyConfigured("PayPal simulado requiere el perfil local y procedencia simulada.")
    if environment in {PaymentEnvironment.SANDBOX, PaymentEnvironment.LIVE} and (
        settings.PAYMENTS_LIVE_MODE != (environment == PaymentEnvironment.LIVE)
        or settings.MANUAL_SANDBOX != (environment == PaymentEnvironment.SANDBOX)
    ):
        raise ImproperlyConfigured("El perfil y el modo de PayPal no coinciden.")
    return environment


def buyer_allowed(user, environment):
    if environment == PaymentEnvironment.SANDBOX or (
        environment == PaymentEnvironment.SIMULATED and settings.MANUAL_SANDBOX
    ):
        if not settings.MANUAL_SANDBOX or settings.PAYMENTS_LIVE_MODE:
            return False
        allowed = settings.SANDBOX_BUYER_EMAILS
        if allowed is None:
            return user.is_active
        return user.sandbox_buyer and user.email.casefold() in allowed
    if environment == PaymentEnvironment.LIVE:
        return not user.sandbox_buyer
    return environment == PaymentEnvironment.SIMULATED


def require_attempt_environment(attempt, client_environment=None):
    if not attempt.operational_environment or (
        client_environment is not None and client_environment != attempt.environment
    ):
        raise InvalidPayment("El entorno del intento requiere revisión financiera.")


def service_transactions(payments):
    environment = payment_environment()
    if environment == PaymentEnvironment.SIMULATED and not settings.MANUAL_SANDBOX:
        # Las pruebas históricas también manejan facturas sintéticas sin procedencia.
        return payments.filter(transaction_environment__in=[environment, PaymentEnvironment.UNKNOWN])
    if environment != PaymentEnvironment.UNKNOWN:
        return payments.filter(transaction_environment=environment).exclude(transaction_id="")
    return payments.none()


def can_use_transaction(payment):
    environment = payment_environment()
    if not buyer_allowed(payment.id_user, environment):
        return False
    if environment == PaymentEnvironment.SIMULATED and not settings.MANUAL_SANDBOX:
        return payment.transaction_environment in {environment, PaymentEnvironment.UNKNOWN}
    return (
        environment != PaymentEnvironment.UNKNOWN
        and payment.transaction_environment == environment and bool(payment.transaction_id)
    )
