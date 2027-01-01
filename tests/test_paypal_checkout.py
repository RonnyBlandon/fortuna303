from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from applications.payments.checkout import checkout_configuration_error, start_checkout
from applications.payments.models import PaymentAttempt, VpsPayment
from applications.payments.paypal import PayPalOrders
from applications.payments.protocol import InvalidPayment, ProviderUnavailable
from applications.payments.tests import (
    INVOICE, TEST_SECRETS, make_attempt, make_user, oauth, paypal_order, post_paypal, response,
)
from fortuna_303.manual import sandbox_credentials
from tests.test_local_configuration import SANDBOX_INPUT


SECRETS = {**sandbox_credentials(SANDBOX_INPUT),
           "PAYPAL_WEBHOOK_ID": "", "EMAIL": "fortuna@example.invalid"}


def make_sandbox_user(name):
    user = make_user(name)
    user.sandbox_buyer = True
    user.save(update_fields=["sandbox_buyer"])
    return user


@override_settings(
    MANUAL_SANDBOX=True, PAYMENT_ENVIRONMENT="sandbox", FORTUNA_SECRETS=SECRETS,
    SANDBOX_BUYER_EMAILS={f"{name}@example.invalid" for name in (
        "f08d", "f08d-other", *(f"f08d-reject-{index}" for index in range(6)),
    )},
)
class ManualCheckoutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_sandbox_user("f08d")
        cls.other = make_sandbox_user("f08d-other")

    def test_optional_webhook_does_not_disable_checkout(self):
        self.assertEqual(checkout_configuration_error(), "")

    @override_settings(FORTUNA_SECRETS={**SECRETS, "PAYPAL_SANDBOX_MERCHANT_ID": ""})
    def test_missing_sandbox_merchant_blocks_checkout_before_provider(self):
        self.assertIn("PAYPAL_SANDBOX_MERCHANT_ID", checkout_configuration_error())
        with patch("requests.Session.request") as api:
            with self.assertRaisesRegex(ProviderUnavailable, "PAYPAL_SANDBOX_MERCHANT_ID"):
                PayPalOrders()
            with self.assertRaisesRegex(InvalidPayment, "PAYPAL_SANDBOX_MERCHANT_ID"):
                start_checkout(self.user.pk, "first-payment", "", None)
            api.assert_not_called()
        self.assertFalse(PaymentAttempt.objects.exists())

    @override_settings(FORTUNA_SECRETS=TEST_SECRETS)
    def test_authenticated_reconciliation_is_idempotent(self):
        attempt = make_attempt(self.user, "paypal")
        self.client.force_login(self.user)
        path = reverse("payments_app:payment_status", args=[attempt.pk])
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt, "COMPLETED", "COMPLETED"))]) as api:
            self.assertEqual(self.client.post(path).status_code, 302)
            self.assertEqual(self.client.post(path).status_code, 302)
        self.assertEqual(api.call_count, 2)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "paid")
        self.assertEqual(VpsPayment.objects.get().transaction_id, "CAPTURESYNTHETIC")

    @override_settings(FORTUNA_SECRETS=TEST_SECRETS)
    def test_unapproved_or_mismatched_paypal_order_never_credits(self):
        for index, field in enumerate(("unapproved", "merchant", "amount", "id", "currency", "reference")):
            buyer = make_sandbox_user(f"f08d-reject-{index}")
            attempt = make_attempt(buyer, "paypal", suffix=str(index))
            self.client.force_login(buyer)
            path = reverse("payments_app:payment_status", args=[attempt.pk])
            order = paypal_order(attempt, "CREATED" if field == "unapproved" else "APPROVED")
            unit = order["purchase_units"][0]
            if field == "merchant":
                unit["payee"]["merchant_id"] = "OTHERABC23456"
            elif field == "amount":
                unit["amount"]["value"] = "1.00"
            elif field == "id":
                order["id"] = "OTHERORDER"
            elif field == "currency":
                unit["amount"]["currency_code"] = "EUR"
            elif field == "reference":
                unit["reference_id"] = "OTHER"
            with self.subTest(field=field), patch("requests.Session.request", side_effect=[oauth(), response(order)]) as api:
                self.client.post(path, {"paid": 1})
                self.assertEqual(api.call_count, 2)
                self.assertFalse(VpsPayment.objects.exists())
        self.client.get(path, {"success": 1})
        self.assertFalse(VpsPayment.objects.exists())

    def test_foreign_attempt_and_missing_csrf_cannot_reconcile(self):
        attempt = make_attempt(self.user, "paypal")
        path = reverse("payments_app:payment_status", args=[attempt.pk])
        self.client.force_login(self.other)
        with patch("requests.Session.request") as retrieve:
            self.assertEqual(self.client.post(path).status_code,404)
        retrieve.assert_not_called()
        client=Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post(path).status_code,403)

    @override_settings(FORTUNA_SECRETS=TEST_SECRETS)
    def test_renewal_reconciles_the_original_invoice(self):
        invoice = VpsPayment.objects.create(id_user=self.user, **INVOICE)
        attempt = make_attempt(self.user, "paypal", "renewal-vps", invoice.pk)
        self.client.force_login(self.user)
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(attempt)), response({}, 201), response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]) as api:
            self.client.post(reverse("payments_app:payment_status", args=[attempt.pk]))
        self.assertEqual(sum(call.args[1].endswith("/capture") for call in api.call_args_list), 1)
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.payment_method, invoice.total), ("Pagado", "Paypal", INVOICE["total"]))
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_paypal_creation_uses_configured_seller_and_capture_needs_no_webhook(self):
        with patch("requests.Session.request") as send:
            def provider(method,url,**kwargs):
                if url.endswith("/token"): return oauth()
                attempt=PaymentAttempt.objects.get(user=self.user)
                order=paypal_order(attempt,"CREATED")
                order["id"]="ORDERPINNED"
                if method=="POST" and url.endswith("/orders"):
                    self.assertEqual(kwargs["json"]["purchase_units"][0]["payee"], {"merchant_id": "SYNTHETC23456"})
                return response(order,201)
            send.side_effect=provider
            state,_=start_checkout(self.user.pk,"first-payment","",None,"paypal")
        attempt=PaymentAttempt.objects.get(user=self.user)
        self.assertEqual(attempt.provider_customer,"SYNTHETC23456")
        self.assertEqual(state,"open")
        self.client.force_login(self.user)
        with patch("requests.Session.request") as send:
            orders=iter([paypal_order(attempt,"APPROVED"), {}, paypal_order(attempt,"COMPLETED","COMPLETED")])
            send.side_effect=lambda method,url,**kw: oauth() if url.endswith("/token") else response(next(orders),201)
            self.client.post(reverse("payments_app:paypal_confirmation"),{"token":attempt.provider_order})
        self.assertEqual(VpsPayment.objects.get().status,"Pagado")

    def test_paypal_get_cannot_change_configured_or_original_seller(self):
        attempt = make_attempt(self.user, "paypal")
        with PayPalOrders() as paypal:
            paypal.validate_order(attempt, paypal_order(attempt))
            attempt.provider_customer = "OTHERABC23456"
            with self.assertRaises(InvalidPayment):
                paypal.validate_order(attempt, paypal_order(attempt))
            attempt.provider_customer = "SYNTHETC23456"
            order = paypal_order(attempt)
            order["purchase_units"][0]["payee"]["merchant_id"] = "OTHERABC23456"
            with self.assertRaises(InvalidPayment):
                paypal.validate_order(attempt, order)

    def test_unsigned_webhooks_rejected_without_signing_configuration(self):
        attempt = make_attempt(self.user, "paypal")
        with patch("requests.Session.request") as api:
            self.assertEqual(post_paypal(self.client, attempt).status_code, 503)
        api.assert_not_called()
