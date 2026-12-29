from decimal import Decimal, InvalidOperation

from django.core.exceptions import ImproperlyConfigured


FAULTS = {"", "terminal", "provision", "connection", "copy", "history", "remove"}


def sandbox_trading(fault, value):
    if fault not in FAULTS:
        raise ImproperlyConfigured("FORTUNA_SANDBOX_TRADING_FAULT contiene un escenario inválido.")
    try:
        balance = Decimal(value)
        if balance.is_finite() and 0 <= balance <= Decimal("9999999"):
            return fault, balance
    except InvalidOperation:
        pass
    raise ImproperlyConfigured("FORTUNA_SANDBOX_BALANCE requiere un importe entre 0 y 9999999.")
