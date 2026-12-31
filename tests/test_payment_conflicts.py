from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

import requests
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from applications.payments.checkout import FINANCIAL_CONFLICT, OBLIGATION_REVIEW, pending_status_url, start_checkout
from applications.payments.models import ForexPlanPayment, PaymentAttempt, VpsPayment
from applications.payments.recovery import recover_attempt
from applications.payments.tests import (
    PAYPAL_HEADERS, TEST_SECRETS, make_attempt, make_user, oauth, paypal_order, paypal_webhook_response, post_paypal, response,
)
from tests.test_payment_return_budget import run_request
from tests.test_payment_recovery import local_url


DISPOSITION = PaymentAttempt.BuyerDisposition


def closed_paypal(user, suffix="f08iprior"):
    attempt = make_attempt(user, "paypal", suffix=suffix)
    PaymentAttempt.objects.filter(pk=attempt.pk).update(status="closed", return_outcome="cancelled")
    return attempt


def late_paypal_webhook(attempt):
    completed = paypal_order(attempt, "COMPLETED", "COMPLETED", "CAPTURELATEF08I")
    with patch("requests.Session.request", side_effect=lambda method, url, **kw: paypal_webhook_response(
        url, {attempt.provider_order: completed},
    )):
        return post_paypal(Client(), attempt, "CAPTURELATEF08I").status_code


def capture_keys(api):
    return [call.kwargs["headers"]["PayPal-Request-Id"] for call in api.call_args_list if call.args[1].endswith("/capture")]


@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class RecoveryConsistencyTests(TestCase):
    def setUp(self):
        self.user = make_user("f08i")
        self.client.force_login(self.user)

    def status(self, attempt):
        return self.client.post(local_url("payment_status", attempt), HTTP_ACCEPT="application/json").json()

    def finalize(self, attempt):
        return self.client.post(local_url("paypal_finalize", attempt), follow=True)

    def test_exhausted_paypal_resume_offers_explicit_finalization_after_remote_approval(self):
        attempt = make_attempt(self.user, "paypal")
        attempt.buyer_disposition = PaymentAttempt.BuyerDisposition.CANCELLED
        attempt.capture_tracking = PaymentAttempt.CaptureTracking.REQUESTED
        attempt.capture_requested_at = timezone.now()
        attempt.return_cycles = 3
        attempt.return_started_at = timezone.now() - timedelta(minutes=1)
        attempt.return_outcome = "resume_checkout"
        attempt.save(update_fields=["buyer_disposition", "return_cycles", "return_started_at", "return_outcome", "capture_tracking", "capture_requested_at"])
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(attempt, "PAYER_ACTION_REQUIRED")),
            oauth(), response(paypal_order(attempt)),
        ]) as api:
            self.assertEqual(self.client.post(local_url("payment_resume", attempt)).url,
                             "https://www.sandbox.paypal.com/checkoutnow")
            result = self.status(attempt)
            self.assertFalse(result["retry"])
            self.assertEqual(recover_attempt(attempt), "pending")
        self.assertEqual([call.args[0] for call in api.call_args_list], ["POST", "GET", "POST", "GET"])
        confirmation = reverse("payments_app:paypal_confirmation")
        with patch("requests.Session.request") as api:
            page = self.client.get(confirmation, {"token": attempt.provider_order})
            self.assertContains(page, 'action="' + local_url("paypal_finalize", attempt) + '"')
            self.assertNotContains(page, "payment-return.js")
            api.assert_not_called()
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(attempt)), response({}, 201),
            response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]) as api:
            self.assertContains(self.finalize(attempt), "Factura pagada")
            self.assertContains(self.finalize(attempt), "Factura pagada")
        self.assertEqual(len(capture_keys(api)), 1)
        attempt.refresh_from_db()
        self.assertEqual(attempt.return_cycles, 3)
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_explicit_finalization_requires_new_approval_and_confirmed_original_order(self):
        attempt = make_attempt(self.user, "paypal")
        fresh = response(paypal_order(attempt, "PAYER_ACTION_REQUIRED"))
        with patch("requests.Session.request", side_effect=[oauth(), fresh, oauth(), fresh, oauth(), fresh]) as api:
            self.assertEqual(recover_attempt(attempt), "resume_checkout")
            self.assertNotIn("checkoutnow", self.client.get(local_url("payment_resume", attempt)).url)
            self.assertTrue(self.client.post(local_url("payment_resume", attempt)).url.endswith("/checkoutnow"))
            self.assertContains(self.finalize(attempt), "todavía no confirma la aprobación")
        self.assertFalse(capture_keys(api))
        approved = paypal_order(attempt)
        for invalid in (
            {**approved, "id": "OTHERORDER"}, {**approved, "purchase_units": []},
            {**approved, "purchase_units": [{**approved["purchase_units"][0], "payee": {"merchant_id": "OTHER"}}]},
            {**approved, "purchase_units": [{**approved["purchase_units"][0], "amount": {"currency_code": "EUR", "value": "20.00"}}]},
            {**approved, "purchase_units": [{**approved["purchase_units"][0], "amount": {"currency_code": "USD", "value": "19.00"}}]},
        ):
            with patch("requests.Session.request", side_effect=[oauth(), response(invalid)]) as api:
                self.assertContains(self.finalize(attempt), "No se pudo validar el pago")
            self.assertFalse(capture_keys(api))
        attempt.refresh_from_db()
        self.assertEqual((attempt.buyer_disposition, attempt.return_cycles), (DISPOSITION.REAPPROVAL, 0))
        self.assertFalse(VpsPayment.objects.exists())

    def test_approved_paypal_with_no_cycles_and_no_reapproval_is_read_only_in_admin(self):
        attempt = make_attempt(self.user, "paypal")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(return_cycles=3, buyer_disposition=DISPOSITION.RESUMED)
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt))]) as api:
            self.assertFalse(self.status(attempt)["retry"])
            self.assertEqual(recover_attempt(attempt), "pending")
            self.assertNotContains(self.finalize(attempt), 'action="' + local_url("paypal_finalize", attempt) + '"')
        self.assertFalse(capture_keys(api))
        self.assertFalse(VpsPayment.objects.exists())

    def test_ambiguous_automatic_and_explicit_capture_keep_the_original_key(self):
        attempt = make_attempt(self.user, "paypal")
        approved = response(paypal_order(attempt))
        fresh = response(paypal_order(attempt, "PAYER_ACTION_REQUIRED"))
        with patch("requests.Session.request", side_effect=[
            oauth(), approved, requests.Timeout(), approved,
            oauth(), fresh, oauth(), fresh,
            oauth(), approved, requests.Timeout(), approved,
            oauth(), response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]) as api:
            self.assertFalse(self.status(attempt)["retry"])
            self.assertEqual(self.client.post(local_url("payment_cancel", attempt), {"manual": "1"},
                                              HTTP_ACCEPT="application/json").json()["outcome"], "resume_checkout")
            self.client.post(local_url("payment_resume", attempt))
            self.assertContains(self.finalize(attempt), "Ya solicitaste finalizar")
            self.assertContains(self.finalize(attempt), "Ya solicitaste finalizar")
            self.assertEqual(recover_attempt(attempt), "paid")
        original = str(uuid5(NAMESPACE_URL, "fortuna303:paypal:capture:" + attempt.reference))
        self.assertEqual(capture_keys(api), [original, original])
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_explicit_finalization_requires_owner_and_csrf_and_get_has_no_effect(self):
        attempt = make_attempt(self.user, "paypal")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(buyer_disposition=DISPOSITION.REAPPROVAL)
        action = local_url("paypal_finalize", attempt)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        other = Client()
        other.force_login(make_user("f08i-other"))
        with patch("requests.Session.request") as api:
            self.assertEqual(strict.get(action).status_code, 405)
            self.assertEqual(strict.post(action).status_code, 403)
            self.assertEqual(other.post(action).status_code, 404)
            self.client.get(reverse("payments_app:payments"))
            self.client.get(local_url("payment_status", attempt))
            self.client.get(reverse("payments_app:paypal_confirmation"), {"token": attempt.provider_order})
            api.assert_not_called()
        attempt.refresh_from_db()
        self.assertEqual((attempt.return_cycles, attempt.buyer_disposition), (0, DISPOSITION.REAPPROVAL))

    def test_recovery_and_resume_cannot_reopen_link_blocked_during_creation(self):
        original = closed_paypal(self.user)
        original_paid = paypal_order(original, "COMPLETED", "COMPLETED", "CAPTURELATEF08I")

        def provider(method, url, **kwargs):
            if url.endswith("/orders") and method == "POST":
                second = PaymentAttempt.objects.get(status="open")
                self.assertEqual(post_paypal(Client(), original, "CAPTURELATEF08I").status_code, 200)
                return response({**paypal_order(second, "CREATED"), "id": "ORDERSECOND"})
            return paypal_webhook_response(url, {original.provider_order: original_paid})

        with patch("requests.Session.request", side_effect=provider):
            self.assertEqual(start_checkout(self.user.pk, "first-payment", "", None),
                             ("closed", pending_status_url(original)))
        second = PaymentAttempt.objects.get(status="open")
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(second, "CREATED"))]) as query:
            self.assertEqual(recover_attempt(second), OBLIGATION_REVIEW)
            post = self.client.post(local_url("payment_resume", second))
        self.assertEqual(query.call_count, 2)
        self.assertEqual(post.url, pending_status_url(second))
        second.refresh_from_db()
        self.assertNotEqual(second.return_outcome, "resume_checkout")
        self.assertNotContains(self.client.get(pending_status_url(second)), "Continuar con")
        self.assertFalse(VpsPayment.objects.exists())

    def test_review_blocks_stale_paypal_link_and_captures_but_keeps_paid_webhook_as_evidence(self):
        first = closed_paypal(self.user)
        second = make_attempt(self.user, "paypal")
        PaymentAttempt.objects.filter(pk=second.pk).update(return_outcome="resume_checkout", buyer_disposition=DISPOSITION.REAPPROVAL)
        self.assertEqual(late_paypal_webhook(first), 200)
        with patch("requests.Session.request") as api:
            self.assertEqual(self.client.post(local_url("payment_resume", second)).url, pending_status_url(second))
            self.assertEqual(self.status(second)["outcome"], OBLIGATION_REVIEW)
            page = self.finalize(second)
            self.assertContains(page, "Hay una discrepancia en otro intento")
            self.assertNotContains(page, 'action="' + local_url("paypal_finalize", second) + '"')
            api.assert_not_called()
        webhook = {
            "id": "EVENTF08I", "event_type": "PAYMENT.CAPTURE.COMPLETED",
            "resource": {"id": "CAPTURESYNTHETIC", "supplementary_data": {"related_ids": {"order_id": second.provider_order}}},
        }
        completed = response(paypal_order(second, "COMPLETED", "COMPLETED"))
        verified = response({"verification_status": "SUCCESS"})
        with patch("requests.Session.request", side_effect=[oauth(), verified, completed] * 2):
            for _ in range(2):
                reply = self.client.post(reverse("payments_app:webhook_paypal"), webhook,
                                         content_type="application/json", **PAYPAL_HEADERS)
                self.assertEqual(reply.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.conflicting_transaction_id, second.conflicting_transaction_id),
                         ("CAPTURELATEF08I", "CAPTURESYNTHETIC"))
        self.assertEqual((second.status, second.return_outcome, second.fulfilled_payment_id), ("open", FINANCIAL_CONFLICT, None))
        self.assertIsNone(second.transaction_id)
        self.assertFalse(VpsPayment.objects.exists())

    def test_automatic_paypal_budget_stays_at_three_and_15_seconds_across_reload(self):
        attempt = make_attempt(self.user, "paypal")
        page = self.client.get(local_url("payment_status", attempt))
        self.assertContains(page, 'data-wait-ms="15000"')
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt, "CREATED"))] * 3) as api:
            self.assertEqual([self.status(attempt)["retry"] for _ in range(4)], [True, True, False, False])
        self.assertEqual(api.call_count, 6)
        other = Client()
        other.force_login(self.user)
        self.assertNotContains(other.get(local_url("payment_status", attempt)), "payment-return.js")
        attempt.refresh_from_db()
        self.assertEqual(attempt.return_cycles, 3)

    def test_obligation_review_blocks_ambiguous_creation_replay(self):
        first = closed_paypal(self.user)
        with patch("requests.Session.request", side_effect=[oauth(), requests.Timeout()]):
            self.assertEqual(start_checkout(self.user.pk, "first-payment", "", None, "paypal")[0], "open")
        second = PaymentAttempt.objects.get(status="open")
        self.assertIsNone(second.provider_order)
        self.assertEqual(late_paypal_webhook(first), 200)
        with patch("requests.Session.request") as api:
            self.assertEqual(recover_attempt(second), OBLIGATION_REVIEW)
            self.assertEqual(start_checkout(self.user.pk, "first-payment", "", None, "paypal"),
                             ("closed", pending_status_url(first)))
        api.assert_not_called()


@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class ConcurrentRecoveryConsistencyTests(TransactionTestCase):
    def browser(self, user):
        browser = Client()
        browser.force_login(user)
        return browser

    def test_late_evidence_during_creation_admin_lookup_or_buyer_resume_withholds_the_link(self):
        for action in ("creation", "admin", "buyer"):
            with self.subTest(action=action):
                user = make_user(f"f08i-link-{action}")
                first = closed_paypal(user, suffix=action)
                second = None if action == "creation" else make_attempt(user, "paypal", suffix=f"NOW{action}")
                if action == "buyer":
                    PaymentAttempt.objects.filter(pk=second.pk).update(return_outcome="resume_checkout")
                browser = self.browser(user)
                queried, release = Event(), Event()
                prior_order = paypal_order(first, "COMPLETED", "COMPLETED", "CAPTURELATE" + action.upper())

                def provider(method, url, **kwargs):
                    if url.endswith(("/token", "/verify-webhook-signature", "/" + first.provider_order)):
                        return paypal_webhook_response(url, {first.provider_order: prior_order})
                    queried.set()
                    self.assertTrue(release.wait(8))
                    if action == "creation":
                        current = PaymentAttempt.objects.get(user=user, status="open")
                        return response({**paypal_order(current, "CREATED"), "id": "ORDERRACECREATED"})
                    return response(paypal_order(second, "CREATED"))

                def request_link():
                    if action == "creation":
                        return start_checkout(user.pk, "first-payment", "", None)[1]
                    if action == "admin":
                        return recover_attempt(second)
                    return browser.post(local_url("payment_resume", second)).url

                with patch("requests.Session.request", side_effect=provider), ThreadPoolExecutor(max_workers=2) as pool:
                    lookup = pool.submit(run_request, request_link)
                    self.assertTrue(queried.wait(8))
                    try:
                        evidence = pool.submit(run_request, lambda: post_paypal(Client(), first, "CAPTURELATE" + action.upper()).status_code)
                        self.assertEqual(evidence.result(5), 200)
                    finally:
                        release.set()
                    result = lookup.result(5)
                if action == "creation":
                    self.assertEqual(result, pending_status_url(first))
                    second = PaymentAttempt.objects.get(user=user, status="open")
                    self.assertEqual(second.provider_order, "ORDERRACECREATED")
                else:
                    self.assertEqual(result, OBLIGATION_REVIEW if action == "admin" else pending_status_url(second))
                self.assertNotContains(browser.get(pending_status_url(second)), "Continuar con")

    def test_webhook_committed_during_paypal_return_prevents_capture(self):
        user = make_user("f08i-return-race")
        first = closed_paypal(user)
        second = make_attempt(user, "paypal")
        browser = self.browser(user)
        queried, release = Event(), Event()
        orders = {first.provider_order: paypal_order(first, "COMPLETED", "COMPLETED", "CAPTURELATEF08I")}

        def query_order(method, url, **kwargs):
            if url.endswith(("/token", "/verify-webhook-signature", "/" + first.provider_order)):
                return paypal_webhook_response(url, orders)
            if method == "GET":
                queried.set()
                self.assertTrue(release.wait(8))
                return response(paypal_order(second))
            self.fail("Se intentó capturar una obligación en revisión.")

        with patch("requests.Session.request", side_effect=query_order) as api, ThreadPoolExecutor(max_workers=2) as pool:
            returned = pool.submit(run_request, lambda: browser.post(
                local_url("payment_status", second), HTTP_ACCEPT="application/json",
            ))
            self.assertTrue(queried.wait(8))
            try:
                webhook = pool.submit(run_request, lambda: post_paypal(Client(), first, "CAPTURELATEF08I").status_code)
                self.assertEqual(webhook.result(5), 200)
            finally:
                release.set()
            self.assertEqual(returned.result(5).json()["outcome"], OBLIGATION_REVIEW)
        self.assertFalse(capture_keys(api))
        self.assertFalse(VpsPayment.objects.exists())

    def test_late_webhook_serializes_with_capture_and_two_buyer_posts_capture_at_most_once(self):
        user = make_user("f08i-finalize-race")
        first = closed_paypal(user)
        second = make_attempt(user, "paypal")
        PaymentAttempt.objects.filter(pk=second.pk).update(buyer_disposition=DISPOSITION.REAPPROVAL, return_cycles=3)
        buyer, other_tab = self.browser(user), self.browser(user)
        capture_started, release, webhook_started = Event(), Event(), Event()
        webhook_pid = []
        action_url = local_url("paypal_finalize", second)

        def provider(method, url, **kwargs):
            if url.endswith(("/token", "/verify-webhook-signature", "/" + first.provider_order)):
                return paypal_webhook_response(url, {
                    first.provider_order: paypal_order(first, "COMPLETED", "COMPLETED", "CAPTURELATEF08I"),
                })
            if url.endswith("/capture"):
                capture_started.set()
                self.assertTrue(release.wait(8))
                return response({}, 201)
            return response(paypal_order(second, "COMPLETED", "COMPLETED") if release.is_set() else paypal_order(second))

        def send_webhook():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                webhook_pid.append(cursor.fetchone()[0])
            webhook_started.set()
            return post_paypal(Client(), first, "CAPTURELATEF08I").status_code

        with patch("requests.Session.request", side_effect=provider) as api, ThreadPoolExecutor(max_workers=3) as pool:
            finalizing = pool.submit(run_request, lambda: buyer.post(action_url))
            self.assertTrue(capture_started.wait(8))
            try:
                duplicate = pool.submit(run_request, lambda: other_tab.post(action_url, follow=True))
                self.assertContains(duplicate.result(5), "otra operación en curso")
                late = pool.submit(run_request, send_webhook)
                self.assertTrue(webhook_started.wait(5))
                deadline = monotonic() + 4
                waiting_for = []
                with connection.cursor() as cursor:
                    while monotonic() < deadline:
                        cursor.execute("SELECT pg_blocking_pids(%s)", (webhook_pid[0],))
                        waiting_for, = cursor.fetchone()
                        if waiting_for:
                            break
                        sleep(0.02)
                self.assertTrue(waiting_for, "El webhook debe esperar el bloqueo financiero de la captura en curso.")
            finally:
                release.set()
            self.assertEqual(finalizing.result(5).status_code, 302)
            self.assertEqual(late.result(5), 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.return_outcome, first.conflicting_transaction_id), (FINANCIAL_CONFLICT, "CAPTURELATEF08I"))
        self.assertEqual((second.status, second.return_cycles), ("paid", 3))
        self.assertEqual(len(capture_keys(api)), 1)
        self.assertEqual(VpsPayment.objects.count(), 1)


class ConflictEvidenceMigrationTests(TransactionTestCase):
    def test_0008_preserves_a_0007_review_and_original_payment_reference(self):
        runner = MigrationExecutor(connection)
        latest = runner.loader.graph.leaf_nodes()
        previous = [("payments", "0007_payment_recovery_state") if app == "payments" else (app, name)
                    for app, name in latest]
        runner.migrate(previous)
        try:
            history = MigrationExecutor(connection).loader.project_state(previous).apps
            user = make_user("f08i-migration", history)
            paid = history.get_model("payments", "PaymentAttempt").objects.create(
                user=user, service="first-payment", provider="paypal", amount="20.00", description="Sintético",
                status="paid", return_outcome=FINANCIAL_CONFLICT, buyer_disposition=DISPOSITION.RESUMED, return_cycles=3,
                provider_order="ORDERHISTORIC", transaction_id="CAPTUREHISTORIC", fulfilled_payment_id=1,
            )
        finally:
            MigrationExecutor(connection).migrate(latest)
        current = PaymentAttempt.objects.get(pk=paid.pk)
        self.assertEqual(
            (current.status, current.return_outcome, current.buyer_disposition, current.return_cycles,
             current.provider_order, current.transaction_id, current.fulfilled_payment_id, current.conflicting_transaction_id),
            ("paid", FINANCIAL_CONFLICT, DISPOSITION.RESUMED, 3, "ORDERHISTORIC", "CAPTUREHISTORIC", 1, ""),
        )
