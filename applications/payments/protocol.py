
import re
from urllib.parse import urlsplit
from uuid import UUID


class InvalidPayment(ValueError):
    """La operación o los datos no coinciden con el pago local."""


class TraderPaymentOwnershipConflict(InvalidPayment):
    """El titular del pago de gestión difiere del titular de la gestión."""


class ProviderUnavailable(Exception):
    """Fallo recuperable o estado remoto todavía desconocido."""


class ProviderResponseError(ProviderUnavailable):
    """El proveedor respondió con un error clasificado para el comprador."""

    def __init__(self, outcome):
        self.outcome = outcome
        super().__init__(outcome)


class CheckoutNotCreated(ProviderResponseError):
    """La solicitud de apertura fue rechazada antes de crear una orden."""


def parse_reference(reference):
    if isinstance(reference, str) and re.fullmatch(r"fp3_[0-9a-f]{32}", reference):
        return UUID(hex=reference[4:])
    raise InvalidPayment("Referencia de pago no reconocida.")


def valid_identifier(value, prefix=""):
    return (
        isinstance(value, str)
        and value.startswith(prefix)
        and len(value) > len(prefix)
        and re.fullmatch(r"[A-Za-z0-9_-]{1,255}", value) is not None
    )


def checkout_url(value, hostname):
    if isinstance(value, str) and not re.search(r"[\s\\]", value):
        try:
            url = urlsplit(value)
        except ValueError:
            pass
        else:
            if url.scheme == "https" and url.netloc == hostname:
                return value
    raise ProviderUnavailable("El proveedor no devolvió una URL de pago válida.")
