
import re
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

import requests
from django.conf import settings
from django.urls import reverse

from fortuna_303.settings.secrets import get_secret

from .protocol import InvalidPayment, ProviderUnavailable, checkout_url, valid_identifier


class PayPalOrders:
    def __init__(self):
        self.live = settings.PAYMENTS_LIVE_MODE
        self.api = "https://api-m.paypal.com" if self.live else "https://api-m.sandbox.paypal.com"
        self.host = "www.paypal.com" if self.live else "www.sandbox.paypal.com"
        self.merchant = settings.FORTUNA_SECRETS.get("PAYPAL_MERCHANT_ID")
        if not isinstance(self.merchant, str) or not re.fullmatch(r"[2-9A-HJ-NP-Z]{13}", self.merchant):
            raise ProviderUnavailable("Falta configurar el comercio PayPal.")
        self.session = requests.Session()
        self.session.trust_env = False
        self.token = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.session.close()

    def _json(self, method, path, **kwargs):
        try:
            response = self.session.request(method, self.api + path, timeout=(3, 10), allow_redirects=False, **kwargs)
            if not 200 <= response.status_code < 300:
                raise ProviderUnavailable("PayPal no confirmó la solicitud.")
            data = response.json()
        except (requests.RequestException, ValueError) as error:
            raise ProviderUnavailable("No se pudo obtener una respuesta válida de PayPal.") from error
        if not isinstance(data, dict):
            raise ProviderUnavailable("Formato de respuesta PayPal inválido.")
        return data

    def _request(self, method, path, request_id=None, **kwargs):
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
        headers = {"Authorization": f"Bearer {self.token}", "Prefer": "return=representation"}
        if request_id:
            headers["PayPal-Request-Id"] = str(request_id)
        return self._json(method, path, headers=headers, **kwargs)

    def create_order(self, attempt):
        return self._request("POST", "/v2/checkout/orders", request_id=attempt.pk, json={
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": attempt.reference,
                "custom_id": attempt.reference,
                "payee": {"merchant_id": self.merchant},
                "description": attempt.description,
                "amount": {"currency_code": "USD", "value": f"{attempt.amount:.2f}"},
            }],
            "payment_source": {"paypal": {"experience_context": {
                "brand_name": "Fortuna 303",
                "payment_method_preference": "IMMEDIATE_PAYMENT_REQUIRED",
                "user_action": "PAY_NOW",
                "return_url": "https://fortuna303.com" + reverse("payments_app:paypal_confirmation"),
                "cancel_url": "https://fortuna303.com" + reverse("payments_app:payments"),
            }}},
        })

    def order(self, order_id):
        if not valid_identifier(order_id):
            raise InvalidPayment("Orden PayPal inválida.")
        return self._request("GET", f"/v2/checkout/orders/{order_id}")

    def capture(self, attempt):
        # Una clave para crear la orden y otra, estable, para capturarla.
        capture_key = uuid5(NAMESPACE_URL, "fortuna303:paypal:capture:" + attempt.reference)
        return self._request("POST", f"/v2/checkout/orders/{attempt.provider_order}/capture",
                             request_id=capture_key, json={})

    def approval_url(self, order):
        for link in order.get("links") or ():
            if isinstance(link, dict) and link.get("rel") in {"approve", "payer-action"}:
                return checkout_url(link.get("href"), self.host)
        raise ProviderUnavailable("PayPal no devolvió un enlace de aprobación.")

    def verify_webhook(self, event, headers):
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
                and unit["payee"]["merchant_id"] == self.merchant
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
        if order["status"] == "VOIDED":
            return "closed", None
        payments = unit.get("payments") or {}
        if not isinstance(payments, dict):
            raise InvalidPayment("Formato de capturas PayPal inválido.")
        captures = payments.get("captures", [])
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
        if order["status"] == "COMPLETED" and capture.get("status") == "COMPLETED" and capture.get("final_capture") is True:
            return "paid", capture["id"]
        if capture.get("status") in {"DECLINED", "FAILED", "DENIED"}:
            return "closed", None
        return "open", None
