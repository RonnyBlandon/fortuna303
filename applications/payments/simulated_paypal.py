import re
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.urls import reverse

from .environment import PaymentEnvironment, payment_environment, require_attempt_environment
from .models import PaymentAttempt
from .protocol import InvalidPayment, ProviderResponseError


MERCHANT = "F3RTUNADEM333"
ORDER_PREFIX = "F303SIM-"
ORDER_PATH = "/v2/checkout/orders"


def enabled():
    return settings.MANUAL_SANDBOX and settings.SIMULATED_PAYPAL and payment_environment() == PaymentEnvironment.SIMULATED


def approval_path(order_id):
    if isinstance(order_id, str) and re.fullmatch(ORDER_PREFIX + r"[a-f0-9]{32}", order_id):
        return reverse("payments_app:simulated_paypal", args=[UUID(hex=order_id[len(ORDER_PREFIX):])])
    raise InvalidPayment("Orden simulada inválida.")


@transaction.atomic
def respond(method, path, request_id, payload):
    if not enabled():
        raise InvalidPayment("PayPal simulado requiere el Sandbox local.")
    if path.startswith("/v2/payments/"):
        return simulated_refund(method, path, request_id, payload)
    creating = method == "POST" and path == ORDER_PATH
    if creating:
        selector = {"pk": request_id}
    else:
        match = re.fullmatch(ORDER_PATH + "/" + ORDER_PREFIX + r"([a-f0-9]{32})(/capture)?", path)
        if not match or (method, bool(match[2])) not in {("GET", False), ("POST", True)}:
            raise InvalidPayment("Solicitud PayPal simulada inválida.")
        selector = {"pk": UUID(hex=match[1])}
    attempt = PaymentAttempt.objects.select_for_update().filter(provider=PaymentAttempt.Provider.PAYPAL, **selector).first()
    if attempt is None:
        raise InvalidPayment("Orden simulada inexistente.")
    require_attempt_environment(attempt, PaymentEnvironment.SIMULATED)
    order_id = ORDER_PREFIX + attempt.pk.hex
    status = attempt.simulated_order_status
    amount = {"value": f"{attempt.amount:.2f}", "currency_code": "USD"}
    if creating:
        unit, = payload["purchase_units"]
        if unit["reference_id"] != attempt.reference or unit["amount"] != amount:
            raise InvalidPayment("La solicitud simulada no coincide con el intento.")
        status = status or "CREATED"
    elif not status:
        raise InvalidPayment("Orden simulada inexistente.")
    elif method == "POST":
        if status not in {"APPROVED", "COMPLETED"}:
            raise ProviderResponseError("paypal_approval_needed")
        status = "COMPLETED"
    if status != attempt.simulated_order_status:
        attempt.simulated_order_status = status
        attempt.save(update_fields=["simulated_order_status"])
    unit = {
        "reference_id": attempt.reference, "custom_id": attempt.reference, "amount": amount,
        "payee": {"merchant_id": MERCHANT},
    }
    if status == "COMPLETED":
        unit["payments"] = {"captures": [{
            "id": "F303CAP-" + attempt.pk.hex, "custom_id": attempt.reference, "amount": amount,
            "status": "COMPLETED", "final_capture": True,
        }]}
    if status == "COMPLETED":
        from decimal import Decimal
        refunds = list(attempt.refunds.filter(provider_refund_id__startswith="F303REF-"))
        if refunds:
            total = sum((r.amount for r in refunds), Decimal("0.00"))
            unit["payments"]["captures"][0]["status"] = "REFUNDED" if total == attempt.amount else "PARTIALLY_REFUNDED"
            unit["payments"]["refunds"] = [simulated_refund_data(r) for r in refunds]
    return {
        "id": order_id, "intent": "CAPTURE", "status": status, "purchase_units": [unit],
        "links": [{"rel": "approve", "method": "GET", "href": approval_path(order_id)}] if status == "CREATED" else [],
    }

def simulated_refund_data(refund):
    attempt = refund.attempt
    return {"id": refund.provider_refund_id, "status": "COMPLETED",
            "amount": {"currency_code": "USD", "value": f"{refund.amount:.2f}"},
            "invoice_id": "F303R-" + refund.pk.hex,
            "links": [{"rel": "up", "href": "https://api-m.sandbox.paypal.com/v2/payments/captures/" + attempt.transaction_id}]}


def simulated_refund(method, path, request_id, payload):
    from .models import PaymentRefund
    create = re.fullmatch(r"/v2/payments/captures/(F303CAP-[a-f0-9]{32})/refund", path)
    read = re.fullmatch(r"/v2/payments/refunds/(F303REF-[a-f0-9]{32})", path)
    if method == "POST" and create:
        refund = PaymentRefund.objects.select_for_update().select_related("attempt__user").filter(
            pk=request_id, attempt__transaction_id=create[1]).first()
        if not refund:
            raise InvalidPayment("Reembolso simulado no reconocido.")
        require_attempt_environment(refund.attempt, PaymentEnvironment.SIMULATED)
        if payload.get("amount") != {"currency_code": "USD", "value": f"{refund.amount:.2f}"}:
            raise InvalidPayment("Importe simulado no coincide.")
        if not refund.provider_refund_id:
            refund.provider_refund_id = "F303REF-" + refund.pk.hex
            refund.save(update_fields=["provider_refund_id"])
        return simulated_refund_data(refund)
    if method == "GET" and read:
        refund = PaymentRefund.objects.select_related("attempt__user").filter(provider_refund_id=read[1]).first()
        if refund:
            require_attempt_environment(refund.attempt, PaymentEnvironment.SIMULATED)
            return simulated_refund_data(refund)
    raise InvalidPayment("Reembolso simulado inexistente.")
