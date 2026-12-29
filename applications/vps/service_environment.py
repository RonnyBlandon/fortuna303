from uuid import UUID

from django.conf import settings
from django.core.exceptions import PermissionDenied

from applications.payments.environment import PaymentEnvironment, buyer_allowed, payment_environment


SIMULATED_REMOTE_PREFIX = "f303sim-"


def trading_backend():
    mode = settings.TRADING_BACKEND
    environment = payment_environment()
    if mode == "simulated" and settings.MANUAL_SANDBOX and environment in {
        PaymentEnvironment.SANDBOX, PaymentEnvironment.SIMULATED,
    }:
        return mode
    if mode == "live" and not settings.MANUAL_SANDBOX and environment == PaymentEnvironment.LIVE:
        return mode
    if mode == "test" and not settings.MANUAL_SANDBOX and environment == PaymentEnvironment.SIMULATED:
        return mode
    return "disabled"


def service_user_allowed(user):
    return trading_backend() != "disabled" and user.is_active and buyer_allowed(user, payment_environment())


def remote_allowed(remote_id):
    mode = trading_backend()
    return mode != "disabled" and bool(remote_id) and (
        remote_id.casefold().startswith(SIMULATED_REMOTE_PREFIX) == (mode == "simulated")
    )


def require_remote(remote_id):
    if not remote_allowed(remote_id):
        raise PermissionDenied("La referencia MT5 pertenece a otro entorno.")
def account_remote_allowed(account):
    if not remote_allowed(account.id_client_metaapi):
        return False
    if trading_backend() != "simulated":
        return True
    from .models import Mt5Action

    remote_id = account.id_client_metaapi
    try:
        resource_id = UUID(hex=remote_id.removeprefix(SIMULATED_REMOTE_PREFIX))
    except ValueError:
        return False
    return remote_id == SIMULATED_REMOTE_PREFIX + resource_id.hex and Mt5Action.objects.filter(
        pk=resource_id, user_id=account.id_user_id, login=account.login, server=account.server,
        remote_id=remote_id, finished_at__isnull=False,
    ).exclude(simulated_resource={}).exists()
