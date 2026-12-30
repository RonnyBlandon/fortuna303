
import re
from decimal import Decimal
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

import requests
from django.conf import settings
from django.db import transaction
from django.urls import reverse

from fortuna_303.settings.secrets import get_secret

from .environment import payment_environment, require_attempt_environment
from .protocol import (
    CheckoutNotCreated, InvalidPayment, ProviderResponseError, ProviderUnavailable, checkout_url, valid_identifier,
)


CAPTURE_ERRORS = {
    "CARD_EXPIRED": "expired_card",
    "INSTRUMENT_DECLINED": "invalid_method",
    "REDIRECT_PAYER_FOR_ALTERNATE_FUNDING": "invalid_method",
    "PAYER_ACTION_REQUIRED": "paypal_approval_needed",
    "ORDER_NOT_APPROVED": "paypal_approval_needed",
    "PAYER_CANNOT_PAY": "invalid_method",
    "TRANSACTION_REFUSED": "rejected",
}
CREATE_VALIDATION_ERRORS = {
    "AMOUNT_MISMATCH", "CANNOT_BE_NEGATIVE", "CANNOT_BE_ZERO_OR_NEGATIVE", "CURRENCY_NOT_SUPPORTED",
    "DECIMAL_PRECISION", "DECIMALS_NOT_SUPPORTED", "INVALID_CURRENCY_CODE", "ITEM_TOTAL_MISMATCH",
}
PROCESSOR_OUTCOMES = {
    "0R00": "cancelled",
    "5120": "insufficient_funds",
    "5400": "expired_card",
    "5100": "card_declined",
    "1330": "invalid_method",
    "5180": "invalid_method",
}


def error_issues(data):
    details = data.get("details") if isinstance(data, dict) else None
    if not isinstance(details, list):
        return []
    return [
        detail["issue"] for detail in details
        if isinstance(detail, dict) and isinstance(detail.get("issue"), str)
    ]


class PayPalOrders:
    def __init__(self, *, deadline=None):
        from .simulated_paypal import MERCHANT, enabled

        self.environment = payment_environment()
        self.simulated = enabled()
        self.deadline = deadline
        self.live = settings.PAYMENTS_LIVE_MODE
        self.api = "https://api-m.paypal.com" if self.live else "https://api-m.sandbox.paypal.com"
        self.host = "www.paypal.com" if self.live else "www.sandbox.paypal.com"
        self.merchant = MERCHANT if self.simulated else settings.FORTUNA_SECRETS.get("PAYPAL_MERCHANT_ID")
        if (self.live or self.merchant) and (
            not isinstance(self.merchant, str) or not re.fullmatch(r"[2-9A-HJ-NP-Z]{13}", self.merchant)
        ):
            raise ProviderUnavailable("Falta configurar PAYPAL_MERCHANT_ID válido para el comercio receptor.")
        self.session = None if self.simulated else requests.Session()
        if self.session is not None:
            self.session.trust_env = False
        self.token = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self.session is not None:
            self.session.close()

    def _json(self, method, path, **kwargs):
        remaining = self.deadline - monotonic() if self.deadline is not None else 4.5
        if remaining <= 0:
            raise ProviderUnavailable("Se agotó el plazo de comunicación con PayPal.")
        try:
            timeout = (min(1.5, remaining / 3), min(3, remaining * 2 / 3))
            response = self.session.request(method, self.api + path, timeout=timeout, allow_redirects=False, **kwargs)
            creating = method == "POST" and path == "/v2/checkout/orders"
            if response.status_code in (401, 403):
                error = CheckoutNotCreated if creating else ProviderResponseError
                raise error("authentication_error")
            if response.status_code >= 500:
                raise ProviderResponseError("provider_server")
            if response.status_code == 422 and path.endswith("/capture"):
                for issue in error_issues(response.json()):
                    if issue in CAPTURE_ERRORS:
                        raise ProviderResponseError(CAPTURE_ERRORS[issue])
            if not 200 <= response.status_code < 300:
                if creating and response.status_code == 400:
                    error = response.json()
                    if isinstance(error, dict) and error.get("name") == "INVALID_REQUEST":
                        raise CheckoutNotCreated("invalid")
                if creating and response.status_code == 422:
                    error = response.json()
                    issues = error_issues(error)
                    if (issues and len(issues) == len(error["details"])
                            and all(issue in CREATE_VALIDATION_ERRORS for issue in issues)):
                        raise CheckoutNotCreated("invalid")
                raise ProviderResponseError("provider_error")
            data = response.json()
        except (requests.RequestException, ValueError) as error:
            raise ProviderUnavailable("No se pudo obtener una respuesta válida de PayPal.") from error
        if not isinstance(data, dict):
            raise ProviderUnavailable("Formato de respuesta PayPal inválido.")
        return data

    def authenticate(self):
        if self.simulated:
            return
        if self.token is None:
            credentials = (get_secret("PAYPAL_CLIENT_ID"), get_secret("PAYPAL_CLIENT_SECRET"))
            token = self._json("POST", "/v1/oauth2/token", auth=credentials,
                               data={"grant_type": "client_credentials"})
            access = token.get("access_token")
            kind = token.get("token_type")
            if (
                not isinstance(access, str) or not re.fullmatch(r"[!-~]+", access)
                or not isinstance(kind, str) or kind.casefold() != "bearer"
            ):
                raise ProviderUnavailable("PayPal no devolvió un token OAuth válido.")
            self.token = access

    def _request(self, method, path, request_id=None, **kwargs):
        self.authenticate()
        if self.simulated:
            from .simulated_paypal import respond
            return respond(method, path, request_id, kwargs.get("json"))
        headers = {"Authorization": f"Bearer {self.token}", "Prefer": "return=representation"}
        if request_id:
            headers["PayPal-Request-Id"] = str(request_id)
        return self._json(method, path, headers=headers, **kwargs)

    def order_body(self, attempt):
        body = {
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": attempt.reference,
                "custom_id": attempt.reference,
                "description": attempt.description,
                "amount": {"currency_code": "USD", "value": f"{attempt.amount:.2f}"},
            }],
            "payment_source": {"paypal": {"experience_context": {
                "brand_name": "Fortuna 303",
                "payment_method_preference": "IMMEDIATE_PAYMENT_REQUIRED",
                "user_action": "PAY_NOW",
                "return_url": settings.PAYMENT_RETURN_ORIGIN + reverse("payments_app:paypal_confirmation"),
                "cancel_url": settings.PAYMENT_RETURN_ORIGIN + reverse("payments_app:payment_cancel", args=[attempt.pk]),
            }}},
        }
        if self.merchant:
            body["purchase_units"][0]["payee"] = {"merchant_id": self.merchant}
        return body

    def create_order(self, attempt):
        require_attempt_environment(attempt, self.environment)
        order = self._request("POST", "/v2/checkout/orders", request_id=attempt.pk, json=self.order_body(attempt))
        if not self.merchant:
            # Only our OAuth-authenticated create response can establish the seller.
            # GET responses and browser-supplied orders cannot establish this binding.
            try:
                merchant = order["purchase_units"][0]["payee"]["merchant_id"]
            except (KeyError, IndexError, TypeError):
                raise ProviderUnavailable(
                    "PayPal no identificó el vendedor al crear la orden. Configure PAYPAL_SANDBOX_MERCHANT_ID."
                ) from None
            if not isinstance(merchant, str) or not re.fullmatch(r"[2-9A-HJ-NP-Z]{13}", merchant):
                raise InvalidPayment("PayPal devolvió una identidad de comercio inválida.")
            self.merchant = merchant
            self.validate_order(attempt, order)
            from .models import PaymentAttempt
            with transaction.atomic():
                current = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk, provider="paypal")
                if current.provider_customer and current.provider_customer != merchant:
                    raise InvalidPayment("El comercio PayPal cambió respecto al intento original.")
                current.provider_customer = merchant
                current.save(update_fields=["provider_customer"])
                attempt.provider_customer = merchant
        return order

    def order(self, attempt, order_id=None):
        require_attempt_environment(attempt, self.environment)
        order_id = order_id if order_id is not None else attempt.provider_order
        if not valid_identifier(order_id):
            raise InvalidPayment("Orden PayPal inválida.")
        return self._request("GET", f"/v2/checkout/orders/{order_id}")

    def capture(self, attempt):
        require_attempt_environment(attempt, self.environment)
        # Una clave para crear la orden y otra, estable, para capturarla.
        capture_key = uuid5(NAMESPACE_URL, "fortuna303:paypal:capture:" + attempt.reference)
        return self._request("POST", f"/v2/checkout/orders/{attempt.provider_order}/capture",
                             request_id=capture_key, json={})


    def refund_capture(self, refund):
        attempt = refund.attempt
        require_attempt_environment(attempt, self.environment)
        if not valid_identifier(attempt.transaction_id):
            raise InvalidPayment("Falta la referencia de la captura.")
        result = self._request("POST", f"/v2/payments/captures/{attempt.transaction_id}/refund",
                               request_id=refund.pk, json={
            "amount": {"currency_code": "USD", "value": f"{refund.amount:.2f}"},
            "invoice_id": "F303R-" + refund.pk.hex,
            "note_to_payer": refund.reason,
        })
        if not valid_identifier(result.get("id")):
            raise ProviderUnavailable("PayPal no identificó la devolución.")
        return result["id"]

    def refund_details(self, refund_id):
        if not valid_identifier(refund_id):
            raise InvalidPayment("Identificador de reembolso no válido.")
        data = self._request("GET", f"/v2/payments/refunds/{refund_id}")
        if data.get("id") != refund_id:
            raise InvalidPayment("PayPal devolvió otro reembolso.")
        return data

    def verify_refund_capture(self, attempt):
        order = self.order(attempt)
        unit = self.validate_order(attempt, order)
        payments = unit.get("payments") or {}
        captures = payments.get("captures") or []
        if len(captures) != 1 or order["status"] != "COMPLETED":
            raise InvalidPayment("El cobro original no está confirmado.")
        capture = captures[0]
        if (capture.get("id") != attempt.transaction_id or
                capture.get("custom_id", attempt.reference) != attempt.reference or
                not self._matches_amount(attempt, capture.get("amount")) or
                capture.get("status") not in {"COMPLETED", "PARTIALLY_REFUNDED", "REFUNDED"}):
            raise InvalidPayment("La captura original no coincide.")
        return capture, payments.get("refunds") or []

    def approval_url(self, order):
        if self.simulated:
            from .simulated_paypal import approval_path
            return approval_path(order["id"])
        for link in order.get("links") or ():
            if isinstance(link, dict) and link.get("rel") in {"approve", "payer-action"}:
                return checkout_url(link.get("href"), self.host)
        raise ProviderUnavailable("PayPal no devolvió un enlace de aprobación.")

    def resume_url(self, order, unit):
        relations = {
            "CREATED": {"approve", "payer-action"}, "SAVED": {"approve", "payer-action"},
            "PAYER_ACTION_REQUIRED": {"payer-action"},
        }.get(order["status"], set())
        if not relations or self.has_captures(unit):
            return None
        if self.simulated:
            return self.approval_url(order)
        for link in order.get("links") or ():
            if isinstance(link, dict) and isinstance(link.get("rel"), str) and link["rel"] in relations:
                if link.get("method", "GET") != "GET":
                    continue
                try:
                    return checkout_url(link.get("href"), self.host)
                except ProviderUnavailable:
                    continue
        return None

    @staticmethod
    def has_captures(unit):
        return bool((unit.get("payments") or {}).get("captures"))

    def verify_webhook(self, event, headers):
        if self.simulated:
            raise InvalidPayment("El proveedor simulado no recibe webhooks.")
        webhook_id = settings.FORTUNA_SECRETS.get("PAYPAL_WEBHOOK_ID")
        if not valid_identifier(webhook_id):
            raise ProviderUnavailable("Falta configurar el webhook PayPal.")
        fields = {
            "auth_algo": "PAYPAL-AUTH-ALGO", "cert_url": "PAYPAL-CERT-URL",
            "transmission_id": "PAYPAL-TRANSMISSION-ID", "transmission_sig": "PAYPAL-TRANSMISSION-SIG",
            "transmission_time": "PAYPAL-TRANSMISSION-TIME",
        }
        body = {key: headers.get(header) for key, header in fields.items()}
        if not all(body.values()):
            raise InvalidPayment("Firma PayPal incompleta.")
        response = self._request("POST", "/v1/notifications/verify-webhook-signature",
                                 json={**body, "webhook_id": webhook_id, "webhook_event": event})
        if response.get("verification_status") != "SUCCESS":
            raise InvalidPayment("Firma PayPal inválida.")

    def validate_order(self, attempt, order):
        require_attempt_environment(attempt, self.environment)
        merchant = self.merchant or attempt.provider_customer
        if not merchant or (self.merchant and attempt.provider_customer and self.merchant != attempt.provider_customer):
            raise InvalidPayment("Falta una identidad verificada del vendedor para este intento PayPal.")
        try:
            units = order["purchase_units"]
            unit, = units
            matches = (
                isinstance(units, list)
                and valid_identifier(order["id"])
                and (attempt.provider_order is None or order["id"] == attempt.provider_order)
                and order["intent"] == "CAPTURE"
                and order["status"] in {"CREATED", "SAVED", "APPROVED", "PAYER_ACTION_REQUIRED", "COMPLETED", "VOIDED"}
                and unit["reference_id"] == unit["custom_id"] == attempt.reference
                and unit["payee"]["merchant_id"] == merchant
                and self._matches_amount(attempt, unit["amount"])
            )
        except (KeyError, TypeError, ValueError):
            matches = False
        if not matches:
            raise InvalidPayment("La orden PayPal no coincide con el pago local.")
        return unit

    @staticmethod
    def _matches_amount(attempt, amount):
        if not isinstance(amount, dict):
            return False
        value = amount.get("value")
        return (amount.get("currency_code") == "USD" and isinstance(value, str)
                and re.fullmatch(r"[0-9]{1,7}(\.[0-9]{1,2})?", value) is not None
                and Decimal(value) == attempt.amount)

    def capture_result(self, attempt, order, unit):
        payments = unit.get("payments") or {}
        if not isinstance(payments, dict):
            raise InvalidPayment("Formato de capturas PayPal inválido.")
        captures = payments.get("captures", [])
        if order["status"] == "VOIDED" and captures == []:
            return "closed", None
        if order["status"] == "VOIDED":
            raise InvalidPayment("PayPal informó una orden anulada con captura.")
        if captures == [] and order["status"] != "COMPLETED":
            return "open", None
        try:
            capture, = captures
            valid = (isinstance(captures, list) and valid_identifier(capture["id"])
                     and capture.get("custom_id", attempt.reference) == attempt.reference
                     and self._matches_amount(attempt, capture["amount"]))
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            raise InvalidPayment("La captura PayPal no coincide con el pago local.")
        if (attempt.status == "paid" and attempt.transaction_id == capture["id"] and
                order["status"] == "COMPLETED" and capture.get("status") in {"PARTIALLY_REFUNDED", "REFUNDED"}):
            # A refund does not invalidate the original capture or re-fulfill it.
            return "paid", capture["id"]
        if order["status"] == "COMPLETED" and capture.get("status") == "COMPLETED" and capture.get("final_capture") is True:
            return "paid", capture["id"]
        if order["status"] == "COMPLETED" and capture.get("status") in {"DECLINED", "FAILED", "DENIED"}:
            return "closed", None
        return "open", None

    @staticmethod
    def closed_outcome(order, unit):
        if order["status"] == "VOIDED":
            return "cancelled"
        capture, = unit["payments"]["captures"]
        processor = capture.get("processor_response")
        code = processor.get("response_code") if isinstance(processor, dict) else None
        return PROCESSOR_OUTCOMES.get(code, "rejected") if isinstance(code, str) else "rejected"
