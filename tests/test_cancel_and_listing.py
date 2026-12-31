from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch
from contextlib import nullcontext

from django.template.loader import render_to_string
from django.core.paginator import Paginator
from django.test import SimpleTestCase

from applications.payments.models import PaymentAttempt, VpsPayment
from applications.payments.paypal import PayPalOrders
from applications.payments.protocol import ProviderResponseError
from applications.payments.recovery import cancel_return, can_cancel_return, can_close_cancelled
from applications.payments.views import payment_rows, status_message, PaymentCancellationView


class CheckoutCancellationTests(SimpleTestCase):
    def attempt(self, tracking="ready"):
        return SimpleNamespace(
            provider="paypal", status="open", operational_environment=True, provider_order="ORDERTEST",
            financial_review=False, return_cycles=3, return_started_at=None, cancellation_checked_at=None,
            buyer_disposition="", capture_tracking=tracking, capture_requested_at=None,
            refresh_from_db=Mock(), save=Mock(), return_outcome="", user_id=1,
        )

    def test_cancel_is_independent_of_previous_confirmation_budget(self):
        attempt = self.attempt()
        self.assertTrue(can_cancel_return(attempt))
        self.assertTrue(PaymentCancellationView().can_auto_process(attempt))

    def test_verified_abandoned_order_is_closed_without_capture(self):
        attempt = self.attempt()
        api = Mock()
        api.order.return_value = {"status": "CREATED"}
        api.validate_order.return_value = {}
        api.has_captures.return_value = False
        def persist(a, state, reference, **kwargs):
            a.status, a.return_outcome = state, kwargs["reason"]
            return state
        with patch("applications.payments.recovery.reconciliation_lock", return_value=nullcontext(True)), \
             patch("applications.payments.recovery.PayPalOrders", return_value=nullcontext(api)), \
             patch("applications.payments.recovery.settle_paypal", return_value=("open", "")), \
             patch("applications.payments.recovery.record_result", side_effect=persist) as close, \
             patch("applications.payments.recovery.store_observation"), \
             patch("applications.payments.recovery.blocking_review", return_value=False), \
             patch("applications.payments.recovery.buyer_outcome", side_effect=lambda a, **kw: a.return_outcome):
            self.assertEqual(cancel_return(attempt), "cancelled")
        close.assert_called_once_with(attempt, "closed", None, reason="cancelled", local_cancel=True)
        api.capture.assert_not_called()

    def test_uncertain_capture_is_not_closed(self):
        a = self.attempt()
        a.buyer_disposition = "cancelled"
        self.assertTrue(can_close_cancelled(a, False))
        self.assertFalse(can_close_cancelled(a, True))
        for tracking in ("requested", "pending", "unknown"):
            a.capture_tracking = tracking
            self.assertFalse(can_close_cancelled(a, False))
        a.capture_tracking = "ready"
        a.capture_requested_at = datetime.now()
        self.assertFalse(can_close_cancelled(a, False))

    def test_unclassified_provider_http_error_is_not_pending(self):
        provider = SimpleNamespace(deadline=None, api="https://example.invalid", session=Mock())
        provider.session.request.return_value = Mock(status_code=422, json=lambda: {"details": [{"issue": "UNKNOWN"}]})
        with self.assertRaises(ProviderResponseError) as raised:
            PayPalOrders._json(provider, "POST", "/v2/checkout/orders/example/capture")
        self.assertEqual(raised.exception.outcome, "provider_error")

    def test_error_and_cancel_messages_do_not_say_waiting_confirmation(self):
        a = self.attempt()
        a.buyer_disposition = "cancelled"
        for state in ("temporary_error", "invalid", "cancel_review", "pending"):
            self.assertNotIn("Pago pendiente de confirmación", status_message(a, state))
        a.status = "closed"
        self.assertEqual(status_message(a, "cancelled"), "Pago cancelado.")


class PaymentListingTests(SimpleTestCase):
    def test_paid_invoice_once_and_cancelled_attempt_in_same_table(self):
        paid = VpsPayment(id=7, status="Pagado", created_date=date(2026, 12, 29),
                          expiration=date(2027, 1, 29), total=Decimal("70"), payment_method="Paypal",
                          transaction_id="CAPTURETEST")
        paid_attempt = PaymentAttempt(service="first-payment", status="paid", fulfilled_payment_id=7,
                                      provider="paypal", amount=70, created_at=datetime(2026, 12, 29))
        cancel = PaymentAttempt(service="first-payment", status="closed", provider="paypal", return_outcome="cancelled",
                                amount=70, created_at=datetime(2026, 12, 29))
        paid_attempt._prefetched_objects_cache = {"refunds": []}
        rows = payment_rows([paid], [cancel, paid_attempt], "renewal-vps", "first-payment")
        self.assertEqual([(row["id"], row["status"]) for row in rows], [(7, "Pagado"), (None, "Cancelado")])
        html = render_to_string("payments/payment-table.html", {
            "title": "VPS + Copytrading", "section_id": "vps", "page": Paginator(rows, 10).page(1),
            "renewal": "renewal-vps", "page_param": "vps_page",
        })
        self.assertIn("#7", html)
        self.assertIn("Cancelado", html)
        self.assertNotIn("Intentos recientes", html)
        self.assertEqual(html.count("#7"), 1)

    def test_unpaid_renewal_displays_cancelled_status_without_duplicate_invoice(self):
        invoice = VpsPayment(id=8, status="Pagar", created_date=date(2026, 12, 29),
                             expiration=date(2027, 1, 29), total=Decimal("70"))
        cancel = PaymentAttempt(service="renewal-vps", status="closed", provider="paypal", return_outcome="cancelled",
                                target_payment_id=8, amount=70, created_at=datetime(2026, 12, 29))
        rows = payment_rows([invoice], [cancel], "renewal-vps", "first-payment")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "Cancelado")
        self.assertEqual(rows[0]["id"], 8)
        self.assertIn("/payments/status/", rows[0]["attempt_url"])

    def test_partial_refund_visible_on_original_paid_invoice(self):
        paid = VpsPayment(id=7, status="Pagado", created_date=date(2026, 12, 29),
                          expiration=date(2027, 1, 29), total=Decimal("70"), payment_method="Paypal",
                          transaction_id="CAPTURETEST")
        attempt = PaymentAttempt(service="first-payment", status="paid", fulfilled_payment_id=7,
                                 provider="paypal", amount=70, created_at=datetime(2026, 12, 29))
        attempt._prefetched_objects_cache = {"refunds": [
            SimpleNamespace(amount=Decimal("20"), status="completed"),
            SimpleNamespace(amount=Decimal("5"), status="pending")]}
        rows = payment_rows([paid], [attempt], "renewal-vps", "first-payment")
        self.assertEqual(len(rows), 1)
        self.assertIn("Reembolso parcial", rows[0]["status"])
        self.assertEqual(rows[0]["total"], Decimal("70"))

class RefundWebhookTests(SimpleTestCase):
    def test_only_verified_refund_event_is_reconciled(self):
        import json
        from django.test import RequestFactory
        from applications.payments.views import WebhookPayPalView
        from applications.payments.protocol import InvalidPayment
        for event_type in ("PAYMENT.CAPTURE.REFUNDED", "PAYMENT.REFUND.PENDING", "PAYMENT.REFUND.FAILED"):
            req = RequestFactory().post("/webhook-paypal/", data=json.dumps({
                "id": "WH-TEST", "event_type": event_type, "resource": {"id": "REFUND-TEST"}}),
                content_type="application/json")
            with patch("applications.payments.views.PayPalOrders") as provider, patch(
                    "applications.payments.refund_service.reconcile_refund") as reconcile:
                client = provider.return_value.__enter__.return_value
                client.verify_webhook.side_effect = InvalidPayment("Firma inválida")
                self.assertEqual(WebhookPayPalView.as_view()(req).status_code, 400)
                reconcile.assert_not_called()
                client.verify_webhook.side_effect = None
                reconcile.return_value = SimpleNamespace(status="completed")
                self.assertEqual(WebhookPayPalView.as_view()(req).status_code, 200)
                reconcile.assert_called_once_with("REFUND-TEST", paypal=client)
