from concurrent.futures import ThreadPoolExecutor
from re import DOTALL, search
from threading import Barrier, Event
from unittest.mock import patch

import requests
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from applications.payments.models import PaymentAttempt, VpsPayment
from applications.payments.tests import (
    PAYPAL_HEADERS, TEST_SECRETS, make_attempt, make_user, oauth, paypal_order, response,
)
from tests.test_paypal_checkout import SECRETS, make_sandbox_user


def status_url(attempt):
    return reverse("payments_app:payment_status", args=[attempt.pk])


@override_settings(
    MANUAL_SANDBOX=True, PAYMENT_ENVIRONMENT="sandbox", FORTUNA_SECRETS=SECRETS,
    SANDBOX_BUYER_EMAILS={"f08e@example.invalid", "f08e-other@example.invalid"},
)
class AutomaticPaymentReturnTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = make_sandbox_user("f08e")
        cls.other = make_sandbox_user("f08e-other")

    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.buyer)

    def returned_form(self, attempt):
        url = reverse("payments_app:paypal_confirmation")
        page = self.client.get(url, {"token": attempt.provider_order})
        fields = {"token": attempt.provider_order}
        self.assertContains(page, "Estamos procesando tu pago.")
        self.assertContains(page, "payment-return.js")
        self.assertContains(page, '<progress id="payment-progress"')
        self.assertContains(page, f'<form method="post" action="{url}" id="payment-reconciliation" hidden')
        self.assertNotContains(page, "Factura pagada")
        form = search(r'<form[^>]+id="payment-reconciliation"[^>]*>(.*?)</form>', page.content.decode(), flags=DOTALL)
        self.assertNotIn("<button", form[1])
        fields["csrfmiddlewaretoken"] = search(r'name="csrfmiddlewaretoken" value="([^"]+)"', form[1])[1]
        return url, fields

    def reconcile(self, url, fields, outcome, retry=False):
        result = self.client.post(url, fields, HTTP_ACCEPT="application/json")
        self.assertEqual(result.status_code, 200)
        self.assertIn("no-store", result["Cache-Control"])
        body = result.json()
        self.assertEqual((body["outcome"], body["retry"]), (outcome, retry))
        return body

    def assert_confirmed(self, attempt, body):
        self.assertEqual(body["url"], status_url(attempt))
        page = self.client.get(body["url"])
        self.assertContains(page, "Pago confirmado.")
        self.assertContains(page, attempt.description)
        payment = VpsPayment.objects.get(id_user=self.buyer)
        self.assertContains(page, f"#{payment.pk}")
        self.assertContains(page, payment.transaction_id)
        self.assertContains(page, "Período facturado")
        self.assertNotContains(page, "payment-return.js")

    def paypal_attempt(self, buyer=None):
        owner = buyer or self.buyer
        attempt = make_attempt(owner, "paypal", suffix=str(owner.pk))
        attempt.provider_customer = "SYNTHETC23456"
        attempt.save(update_fields=["provider_customer"])
        return attempt

    def test_paypal_return_without_webhook_and_reload(self):
        attempt = self.paypal_attempt()
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(attempt)), response({}, 201),
            response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]) as api:
            url, fields = self.returned_form(attempt)
            api.assert_not_called()
            self.assertEqual(self.client.post(url, {"token": attempt.provider_order}).status_code, 403)
            self.assert_confirmed(attempt, self.reconcile(url, fields, "paid"))
            self.reconcile(url, fields, "paid")
            self.assertContains(self.client.get(url, {"token": attempt.provider_order}), "Pago confirmado.")
        self.assertEqual(VpsPayment.objects.count(), 1)
        self.assertEqual([call.args[0] for call in api.call_args_list], ["POST", "GET", "POST", "GET"])
        self.assertTrue(api.call_args_list[2].args[1].endswith(f"/{attempt.provider_order}/capture"))

    def test_paypal_timeout_rechecks_and_never_recaptures_a_pending_capture(self):
        attempt = self.paypal_attempt()
        url, fields = self.returned_form(attempt)
        pending = response(paypal_order(attempt, "APPROVED", "PENDING"))
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(attempt)), requests.Timeout(), pending,
            oauth(), pending, oauth(), response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]) as api:
            self.reconcile(url, fields, "capture_pending", retry=True)
            self.reconcile(url, fields, "capture_pending", retry=True)
            self.assertFalse(VpsPayment.objects.exists())
            self.assert_confirmed(attempt, self.reconcile(url, fields, "paid"))
        captures = [call for call in api.call_args_list if call.args[1].endswith("/capture")]
        self.assertEqual(len(captures), 1)
        self.assertEqual(api.call_args_list[3].args[0], "GET")

    def test_paypal_timeout_with_unavailable_order_retries_via_order_lookup(self):
        attempt = self.paypal_attempt()
        url, fields = self.returned_form(attempt)
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(attempt)), requests.Timeout(), requests.Timeout(),
            oauth(), response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]) as api:
            self.reconcile(url, fields, "temporary_error", retry=False)
            self.assertFalse(VpsPayment.objects.exists())
            self.assert_confirmed(attempt, self.reconcile(url, fields, "paid"))
        self.assertEqual([call.args[0] for call in api.call_args_list], ["POST", "GET", "POST", "GET", "POST", "GET"])
        self.assertEqual(api.call_args_list[3].args[1], api.call_args_list[5].args[1])

    def test_paypal_void_and_decline_do_not_credit(self):
        for order_status, capture, outcome, buyer in (
            ("VOIDED", None, "cancelled", self.buyer),
            ("COMPLETED", "DECLINED", "rejected", self.other),
        ):
            with self.subTest(outcome=outcome):
                self.client.force_login(buyer)
                attempt = self.paypal_attempt(buyer)
                url, fields = self.returned_form(attempt)
                with patch("requests.Session.request", side_effect=[
                    oauth(), response(paypal_order(attempt, order_status, capture)),
                ]) as api:
                    self.reconcile(url, fields, outcome)
                self.assertEqual(api.call_count, 2)
                attempt.refresh_from_db()
                self.assertEqual(attempt.status, PaymentAttempt.Status.CLOSED)
        self.assertFalse(VpsPayment.objects.exists())

    def test_foreign_and_forged_order_cannot_trigger_provider_calls(self):
        own_paypal = self.paypal_attempt()
        foreign_paypal = make_attempt(self.other, "paypal", suffix="other")
        foreign_stripe = make_attempt(self.other, "stripe", service="forex-plan")
        url, fields = self.returned_form(own_paypal)
        with patch("requests.Session.request") as paypal:
            for token in (foreign_paypal.provider_order, "not-a-bound-order", "invalid!"):
                with self.subTest(token=token):
                    self.assertEqual(self.client.get(url, {"token": token}).status_code, 404)
                    self.assertEqual(self.client.post(url, {**fields, "token": token}).status_code, 404)
            self.assertEqual(self.client.get(status_url(foreign_stripe)).status_code, 404)
            self.assertEqual(self.client.post(status_url(foreign_stripe), fields).status_code, 404)
        paypal.assert_not_called()
        self.assertFalse(VpsPayment.objects.exists())

    def test_paypal_rejects_manipulated_seller_before_capture(self):
        attempt = self.paypal_attempt()
        url, fields = self.returned_form(attempt)
        order = paypal_order(attempt)
        order["purchase_units"][0]["payee"]["merchant_id"] = "OTHERABC23456"
        with patch("requests.Session.request", side_effect=[oauth(), response(order)]) as api:
            self.reconcile(url, fields, "invalid")
        self.assertEqual(api.call_count, 2)
        self.assertFalse(VpsPayment.objects.exists())

    @override_settings(
        PAYMENTS_LIVE_MODE=True, PAYMENT_ENVIRONMENT="live", MANUAL_SANDBOX=False, FORTUNA_SECRETS=TEST_SECRETS,
    )
    def test_live_paypal_uses_live_api_and_validated_merchant(self):
        self.buyer.sandbox_buyer = False
        self.buyer.save(update_fields=["sandbox_buyer"])
        attempt = self.paypal_attempt()
        url, fields = self.returned_form(attempt)
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(attempt)), response({}, 201),
            response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]) as api:
            self.assert_confirmed(attempt, self.reconcile(url, fields, "paid"))
        self.assertTrue(all(call.args[1].startswith("https://api-m.paypal.com/") for call in api.call_args_list))

@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class ConcurrentPaymentReturnTests(TransactionTestCase):
    @staticmethod
    def request(callback):
        try:
            return callback()
        finally:
            connections.close_all()

    def test_paypal_webhook_and_simultaneous_returns_capture_and_accredit_once(self):
        buyer = make_user("f08e-paypal-race")
        attempt = make_attempt(buyer, "paypal")
        first_browser, second_browser = Client(), Client()
        first_browser.force_login(buyer)
        second_browser.force_login(buyer)
        capture_started, webhook_read = Event(), Event()
        captures = []
        event = {
            "id": "EVENTF08E", "event_type": "PAYMENT.CAPTURE.COMPLETED",
            "resource": {"id": "CAPTURESYNTHETIC", "supplementary_data": {"related_ids": {
                "order_id": attempt.provider_order,
            }}},
        }

        def api(method, url, **kwargs):
            if url.endswith("/token"):
                return oauth()
            if url.endswith("/verify-webhook-signature"):
                return response({"verification_status": "SUCCESS"})
            if url.endswith("/capture"):
                captures.append(kwargs["headers"]["PayPal-Request-Id"])
                capture_started.set()
                if not webhook_read.wait(timeout=10):
                    raise RuntimeError("El webhook no consultó PayPal durante la captura.")
                return response({}, 201)
            if capture_started.is_set():
                webhook_read.set()
                return response(paypal_order(attempt, "COMPLETED", "COMPLETED"))
            return response(paypal_order(attempt))

        def returned(browser):
            return browser.post(status_url(attempt), HTTP_ACCEPT="application/json")

        def webhook():
            return Client().post(reverse("payments_app:webhook_paypal"), data=event,
                                 content_type="application/json", **PAYPAL_HEADERS)

        with (
            patch("requests.Session.request", side_effect=api),
            patch("applications.payments.checkout.notify_payment") as notify,
            ThreadPoolExecutor(max_workers=3) as pool,
        ):
            first = pool.submit(self.request, lambda: returned(first_browser))
            self.assertTrue(capture_started.wait(timeout=10))
            second = pool.submit(self.request, lambda: returned(second_browser))
            signed = pool.submit(self.request, webhook)
            self.assertEqual(signed.result(timeout=20).status_code, 200)
            self.assertEqual(first.result(timeout=20).json()["outcome"], "paid")
            duplicate = second.result(timeout=20).json()
            self.assertIn(duplicate["outcome"], {"pending", "paid"})
            self.assertFalse(duplicate["retry"])
        self.assertEqual(len(captures), 1)
        notify.assert_called_once()
        self.assertEqual(VpsPayment.objects.count(), 1)
