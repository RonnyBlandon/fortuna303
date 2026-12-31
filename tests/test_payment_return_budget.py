from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Event
from unittest.mock import patch

import requests
from django.db import connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from applications.payments.checkout import pending_status_url, start_checkout
from applications.payments.models import PaymentAttempt, VpsPayment
from applications.payments.tests import (
    INVOICE, TEST_SECRETS, make_attempt, make_user, oauth, paypal_order, post_paypal, response,
)


def status_url(attempt):
    return reverse("payments_app:payment_status", args=[attempt.pk])


def run_request(callback):
    try:
        return callback()
    finally:
        connections.close_all()


@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class PaymentReturnBudgetTests(TestCase):
    def setUp(self):
        self.user = make_user("f08f")
        self.client.force_login(self.user)

    def post_return(self, attempt):
        return self.client.post(status_url(attempt), HTTP_ACCEPT="application/json").json()

    @staticmethod
    def approval_request(method, url, **kwargs):
        if url.endswith("/token"):
            return oauth()
        attempt = PaymentAttempt.objects.get(provider_order__isnull=True)
        return response({**paypal_order(attempt, "CREATED"), "id": "ORDEROTHER"})

    def test_caps_cycles_for_every_tab_and_preserves_pending_checkout(self):
        attempt = make_attempt(self.user, "paypal")
        url = status_url(attempt)
        self.assertContains(self.client.get(url), 'data-wait-ms="15000"')
        with patch("requests.Session.request", side_effect=requests.Timeout("private")) as api:
            for expected in (False, False, False, False, False):
                result = self.post_return(attempt)
                self.assertEqual(result["outcome"], "temporary_error")
                self.assertEqual(result["retry"], expected)
                self.assertIn("comprobación automática terminó", result["message"])
                self.assertNotIn("private", result["message"])
                self.assertNotContains(self.client.get(url), "payment-return.js")
        self.assertEqual(api.call_count, 3)
        attempt.refresh_from_db()
        self.assertEqual((attempt.status, attempt.return_cycles), ("open", 3))
        self.assertFalse(VpsPayment.objects.exists())
        with patch("requests.Session.request") as paypal:
            self.assertEqual(start_checkout(self.user.pk, "first-payment", "", None, "paypal"),
                             ("open", pending_status_url(attempt)))
        paypal.assert_not_called()

    def test_expired_budget_never_starts_a_new_provider_cycle(self):
        attempt = make_attempt(self.user, "paypal")
        attempt.return_started_at = timezone.now() - timedelta(seconds=15)
        attempt.return_cycles = 1
        attempt.save(update_fields=["return_started_at", "return_cycles"])
        with patch("requests.Session.request") as api:
            result = self.post_return(attempt)
        api.assert_not_called()
        self.assertEqual((result["outcome"], result["retry"]), ("pending", False))

    def test_signed_webhook_can_confirm_after_the_return_budget(self):
        attempt = make_attempt(self.user, "paypal")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(
            return_cycles=3, return_started_at=timezone.now() - timedelta(minutes=1),
        )
        with patch("requests.Session.request", side_effect=[
            oauth(), response({"verification_status": "SUCCESS"}), response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]):
            self.assertEqual(post_paypal(Client(), attempt).status_code, 200)
        result = self.post_return(attempt)
        self.assertEqual((result["outcome"], result["retry"]), ("paid", False))
        self.assertContains(self.client.get(result["url"]), "Factura pagada")
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_pending_read_only_page_does_not_use_a_future_return_budget(self):
        attempt = make_attempt(self.user, "paypal")
        form = reverse("payments_app:payment_form", args=["first-payment"])
        expected = pending_status_url(attempt)
        self.assertRedirects(self.client.get(form), expected, fetch_redirect_response=False)
        stale = self.client.post(reverse("payments_app:checkout_session"), {
            "payment-method": "paypal", "type": "first-payment", "terms-and-conditions": "True",
        })
        self.assertRedirects(stale, expected, fetch_redirect_response=False)
        self.assertNotContains(self.client.get(expected), "payment-return.js")
        self.assertContains(self.client.get(status_url(attempt)), "payment-return.js")
        attempt.refresh_from_db()
        self.assertEqual(attempt.return_cycles, 0)

    def test_same_renewal_period_has_one_attempt_and_other_period_can_be_paid(self):
        invoices = [
            VpsPayment.objects.create(id_user=self.user, **INVOICE),
            VpsPayment.objects.create(id_user=self.user, **INVOICE),
            VpsPayment.objects.create(id_user=self.user, **{**INVOICE, "expiration": date(2026, 3, 1)}),
        ]
        attempt = make_attempt(self.user, "paypal", "renewal-vps", invoices[0].pk)
        with patch("requests.Session.request") as api:
            self.assertEqual(start_checkout(self.user.pk, "renewal-vps", "", invoices[1].pk),
                             ("open", pending_status_url(attempt)))
        api.assert_not_called()
        with patch("requests.Session.request", side_effect=self.approval_request) as api:
            self.assertEqual(start_checkout(self.user.pk, "renewal-vps", "", invoices[2].pk),
                             ("open", "https://www.sandbox.paypal.com/checkoutnow"))
        self.assertEqual(api.call_count, 2)
        self.assertEqual(PaymentAttempt.objects.count(), 2)

    def test_unresolved_vps_does_not_block_a_separate_service(self):
        first = make_attempt(self.user, "paypal")
        self.assertEqual(start_checkout(self.user.pk, "first-payment", "", None), ("open", pending_status_url(first)))
        with patch("requests.Session.request", side_effect=self.approval_request) as api:
            result = start_checkout(self.user.pk, "forex-plan", "inicio", None)
        self.assertEqual(result, ("open", "https://www.sandbox.paypal.com/checkoutnow"))
        self.assertEqual(api.call_count, 2)
        self.assertCountEqual(PaymentAttempt.objects.values_list("service", flat=True), ["first-payment", "forex-plan"])

    def test_authentication_and_internal_errors_stop_immediately_without_closing_payment(self):
        for index, (error, outcome, message) in enumerate((
            (response({}, 401), "authentication_error", "autenticación"),
            (RuntimeError("private"), "internal_error", "error interno"),
        )):
            user = make_user(f"f08f-err-{index}")
            self.client.force_login(user)
            attempt = make_attempt(user, "paypal", suffix=str(index))
            with self.subTest(outcome=outcome), patch("requests.Session.request", side_effect=[error]) as api:
                result = self.post_return(attempt)
                self.assertEqual((result["outcome"], result["retry"]), (outcome, False))
                self.assertIn(message, result["message"])
                self.assertNotIn("private", result["message"])
                self.assertEqual(self.post_return(attempt), result)
                api.assert_called_once()
            attempt.refresh_from_db()
            self.assertEqual(attempt.status, "open")

    def test_paypal_known_capture_failure_without_terminal_order_blocks_another_attempt(self):
        attempt = make_attempt(self.user, "paypal")
        approved = response(paypal_order(attempt))
        declined = response({"details": [{"issue": "CARD_EXPIRED"}]}, 422)
        with patch("requests.Session.request", side_effect=[oauth(), approved, declined, approved]) as api:
            result = self.post_return(attempt)
            self.assertEqual((result["outcome"], result["retry"]), ("expired_card", False))
            self.assertIn("tarjeta está vencida", result["message"])
            self.assertEqual(self.post_return(attempt), result)
        self.assertEqual([call.args[0] for call in api.call_args_list], ["POST", "GET", "POST", "GET"])
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "open")
        self.assertFalse(VpsPayment.objects.exists())
        checkout = self.client.get(reverse("payments_app:payment_form", args=["first-payment"]))
        self.assertRedirects(checkout, pending_status_url(attempt), fetch_redirect_response=False)

    def test_paypal_ambiguous_timeout_then_reports_provider_server_error(self):
        attempt = make_attempt(self.user, "paypal")
        approved = response(paypal_order(attempt))
        with patch("requests.Session.request", side_effect=[
            oauth(), approved, requests.Timeout(), response({}, 503),
        ]) as api:
            result = self.post_return(attempt)
        self.assertEqual((result["outcome"], result["retry"]), ("provider_server", False))
        self.assertIn("error interno de su servidor", result["message"])
        self.assertEqual(api.call_args_list[-1].args[0], "GET")
        for call in api.call_args_list:
            self.assertLessEqual(sum(call.kwargs["timeout"]), 4.5)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "open")

    def test_unknown_paypal_issue_preserves_pending_without_exposing_provider_text(self):
        attempt = make_attempt(self.user, "paypal")
        approved = response(paypal_order(attempt))
        with patch("requests.Session.request", side_effect=[
            oauth(), approved, response({"details": [{"issue": "unknown", "description": "private"}]}, 422),
            approved,
        ]):
            result = self.post_return(attempt)
        self.assertEqual((result["outcome"], result["retry"]), ("provider_error", False))
        self.assertIn("PayPal devolvió un error", result["message"])
        self.assertNotIn("private", result["message"])
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "open")

@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class ConcurrentPaymentBudgetTests(TransactionTestCase):
    def test_simultaneous_returns_only_one_provider_call(self):
        user = make_user("f08f-returns")
        attempt = make_attempt(user, "paypal")
        first, second = Client(), Client()
        first.force_login(user)
        second.force_login(user)
        arrived, release = Event(), Event()

        def provider(method, url, **kwargs):
            if url.endswith("/token"):
                return oauth()
            self.assertEqual(method, "GET")
            arrived.set()
            self.assertTrue(release.wait(10))
            return response(paypal_order(attempt, "CREATED"))

        def posted(browser):
            return browser.post(status_url(attempt), HTTP_ACCEPT="application/json").json()

        with patch("requests.Session.request", side_effect=provider) as api, ThreadPoolExecutor(max_workers=2) as pool:
            active = pool.submit(run_request, lambda: posted(first))
            self.assertTrue(arrived.wait(10))
            try:
                duplicate = pool.submit(run_request, lambda: posted(second)).result(timeout=5)
                self.assertEqual((duplicate["outcome"], duplicate["retry"]), ("pending", False))
            finally:
                release.set()
            self.assertTrue(active.result(timeout=10)["retry"])
        self.assertEqual(api.call_count, 2)
        attempt.refresh_from_db()
        self.assertEqual(attempt.return_cycles, 1)

    def test_simultaneous_paypal_checkouts_create_one_order(self):
        user = make_user("f08f-checkouts")
        arrived, release = Event(), Event()

        def provider(method, url, **kwargs):
            if url.endswith("/token"):
                return oauth()
            attempt = PaymentAttempt.objects.get(user=user)
            self.assertEqual(kwargs["headers"]["PayPal-Request-Id"], str(attempt.pk))
            arrived.set()
            self.assertTrue(release.wait(10))
            return response({**paypal_order(attempt, "CREATED"), "id": "ORDERSINGLE"})

        def checked():
            return start_checkout(user.pk, "first-payment", "", None)

        with patch("requests.Session.request", side_effect=provider) as api, ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run_request, checked)
            self.assertTrue(arrived.wait(10))
            try:
                second = pool.submit(run_request, checked)
                attempt = PaymentAttempt.objects.get(user=user)
                self.assertEqual(second.result(timeout=5), ("open", pending_status_url(attempt)))
            finally:
                release.set()
            self.assertEqual(first.result(timeout=10), ("open", "https://www.sandbox.paypal.com/checkoutnow"))
        self.assertEqual(api.call_count, 2)
        self.assertEqual(PaymentAttempt.objects.get().provider_order, "ORDERSINGLE")


class PaymentReturnMigrationTests(TransactionTestCase):
    def test_existing_attempts_keep_provider_reference_and_financial_state(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        previous = [("payments", "0005_trader_payment_ownership") if app == "payments" else (app, name)
                    for app, name in latest]
        executor.migrate(previous)
        try:
            historical = MigrationExecutor(connection).loader.project_state(previous).apps
            buyer = make_user("f08f-migracion", historical)
            attempts = historical.get_model("payments", "PaymentAttempt")
            open_attempt = attempts.objects.create(
                user=buyer, service="first-payment", provider="stripe", provider_order="cs_historical_open",
                provider_customer="cus_historical", amount=20, description="Compra histórica",
            )
            paid_attempt = attempts.objects.create(
                user=buyer, service="stock-plan", provider="paypal", provider_order="ORDERHISTORICAL",
                status="paid", transaction_id="CAPTUREHISTORICAL", fulfilled_payment_id=1,
                amount=797, description="Pago histórico",
            )
        finally:
            MigrationExecutor(connection).migrate(latest)
        for old in (open_attempt, paid_attempt):
            attempt = PaymentAttempt.objects.get(pk=old.pk)
            self.assertEqual(
                (attempt.user_id, attempt.status, attempt.amount, attempt.provider_order,
                 attempt.provider_customer, attempt.transaction_id, attempt.fulfilled_payment_id),
                (old.user_id, old.status, old.amount, old.provider_order,
                 old.provider_customer, old.transaction_id, old.fulfilled_payment_id),
            )
            self.assertEqual((attempt.return_started_at, attempt.return_cycles, attempt.return_outcome), (None, 0, ""))
