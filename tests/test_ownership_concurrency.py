from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock, patch

from django.contrib import admin
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import DatabaseError, IntegrityError, connection, connections, transaction
from django.test import TransactionTestCase
from django.urls import reverse

from applications.payments import admin as payments_admin
from applications.payments.models import TraderPayment
from applications.vps.models import AccountManagement, Mt5Action
from scripts_de_fortuna303 import funtions_payment as billing

from .test_trading_history_and_billing import CUTOFF, END, FRIDAY, START, owner, pay


class OwnershipConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.user, self.account = owner()
        self.other, _ = owner("other", "22")
        self.account.history_synced_at = END.replace(tzinfo=None)
        self.account.save(update_fields=["history_synced_at"])
        self.management = AccountManagement.objects.create(
            id_user=self.user, source_account=self.account, start_date=START.date(),
            end_date=FRIDAY, start_balance=100, net_profit=40,
        )

    def transfer(self, pid=None):
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '5s'")
                if pid is not None:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid.put(cursor.fetchone()[0])
                AccountManagement.objects.filter(pk=self.management.pk).update(id_user=self.other)
        except IntegrityError as error:
            return error.__cause__.diag.constraint_name
        finally:
            connections.close_all()
        return None

    def test_admin_resend_keeps_ownership_stable_between_validation_and_send(self):
        invoice = pay(TraderPayment, self.user, id_management=self.management, status="Pagar")
        build = payments_admin.invoice_mail
        send = EmailMultiAlternatives.send
        outcome = []

        def interleave(invoice):
            message = build(invoice)
            with ThreadPoolExecutor(max_workers=1) as worker:
                outcome.append(worker.submit(self.transfer).result(timeout=6))
            return message

        def check_send(message, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            return send(message, **kwargs)

        action = admin.site._registry[TraderPayment]
        with (
            patch.object(action, "message_user"),
            patch.object(payments_admin, "invoice_mail", side_effect=interleave),
            patch.object(EmailMultiAlternatives, "send", check_send),
        ):
            action.resend_invoice_email(Mock(), TraderPayment.objects.filter(pk=invoice.pk))
        self.management.refresh_from_db()
        self.assertEqual(self.management.id_user_id, invoice.id_user_id)
        self.assertEqual(outcome, ["fortuna_management_owner_fixed"])
        self.assertEqual([message.to for message in mail.outbox], [[self.user.email]])

    def test_weekly_insert_serializes_against_transfer_after_management_read(self):
        remote_reference = billing.unique_remote_reference
        pid = Queue()
        futures = []
        observed_lock = []
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            job_pid = cursor.fetchone()[0]

        with ThreadPoolExecutor(max_workers=1) as worker:
            def interleave(*args):
                future = worker.submit(self.transfer, pid)
                futures.append(future)
                writer_pid = pid.get(timeout=5)
                self.assertNotEqual(writer_pid, job_pid)
                deadline = monotonic() + 2
                with connection.cursor() as cursor:
                    while not future.done() and monotonic() < deadline:
                        cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", (job_pid, writer_pid))
                        if cursor.fetchone()[0]:
                            observed_lock.append(True)
                            break
                        sleep(0.01)
                return remote_reference(*args)

            with patch.object(billing, "unique_remote_reference", side_effect=interleave):
                self.assertTrue(billing.close_week_for_user(self.user.pk, END, CUTOFF))
            outcome = futures[0].result(timeout=6)

        invoice = TraderPayment.objects.get(id_management=self.management)
        self.management.refresh_from_db()
        self.assertEqual(invoice.id_user_id, self.management.id_user_id)
        self.assertEqual(observed_lock, [True])
        self.assertEqual(outcome, "fortuna_management_owner_fixed")
        before = TraderPayment.objects.values().get(pk=invoice.pk)
        self.assertEqual((invoice.total, invoice.status, invoice.transaction_id), (20, "Pagar", ""))
        self.assertTrue(billing.close_week_for_user(self.user.pk, END, CUTOFF))
        self.assertEqual(TraderPayment.objects.values().get(), before)
        self.assertEqual(len(mail.outbox), 1)
        self.assertFalse(Mt5Action.objects.exists())

    def test_unbilled_management_can_be_reassigned_before_weekly_validation(self):
        with ThreadPoolExecutor(max_workers=1) as worker:
            self.assertIsNone(worker.submit(self.transfer).result(timeout=6))
        with self.assertLogs(billing.logger, level="WARNING"):
            self.assertFalse(billing.close_week_for_user(self.user.pk, END, CUTOFF))
        self.assertFalse(TraderPayment.objects.exists())
        self.assertFalse(Mt5Action.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_old_transaction_snapshot_cannot_reassign_management_after_issuance(self):
        snapshot_ready = Event()
        invoice_committed = Event()

        def transfer_from_old_snapshot():
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    cursor.execute("SET LOCAL lock_timeout = '5s'")
                    self.assertFalse(TraderPayment.objects.filter(id_management=self.management).exists())
                    snapshot_ready.set()
                    self.assertTrue(invoice_committed.wait(5))
                    AccountManagement.objects.filter(pk=self.management.pk).update(id_user=self.other)
            except DatabaseError as error:
                return error.__cause__.sqlstate
            finally:
                connections.close_all()
            return None

        with ThreadPoolExecutor(max_workers=1) as worker:
            future = worker.submit(transfer_from_old_snapshot)
            try:
                self.assertTrue(snapshot_ready.wait(5))
                invoice = pay(TraderPayment, self.user, id_management=self.management, status="Pagar")
            finally:
                invoice_committed.set()
            self.assertIn(future.result(timeout=6), ("23503", "23514", "40001"))
        self.management.refresh_from_db()
        self.assertEqual(invoice.id_user_id, self.management.id_user_id)

    def test_issued_payment_cannot_be_reassigned_or_removed_by_queryset(self):
        invoice = pay(TraderPayment, self.user, id_management=self.management, status="Pagar")
        other_management = AccountManagement.objects.create(
            id_user=self.user, start_date=START.date(), end_date=FRIDAY, start_balance=10,
        )
        payments = TraderPayment.objects.filter(pk=invoice.pk)
        for changes in ({"id_user": self.other}, {"id_management": other_management}):
            with self.subTest(changes=tuple(changes)), self.assertRaises(IntegrityError), transaction.atomic():
                payments.update(**changes)
        with self.assertRaises(IntegrityError), transaction.atomic():
            payments.delete()
        with self.assertRaises(IntegrityError), transaction.atomic():
            AccountManagement.objects.filter(pk=self.management.pk).update(id_user=self.other)
        payments.update(status="Pagado", payment_method="Stripe", transaction_id="pi_synthetic_f07d")
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.total, invoice.transaction_id),
                         ("Pagado", 10, "pi_synthetic_f07d"))
        self.assertEqual((invoice.id_user_id, invoice.id_management_id), (self.user.pk, self.management.pk))

    def test_admin_reports_inconsistent_creation_without_exposing_database_error(self):
        self.user.is_staff = self.user.is_superuser = True
        self.user.save(update_fields=["is_staff", "is_superuser"])
        self.client.force_login(self.user)
        form = {
            "id_user": self.other.pk, "id_management": self.management.pk, "status": "Pagar",
            "created_date": START.date().isoformat(), "expiration": FRIDAY.isoformat(), "total": "10.00",
        }
        path = reverse("admin:payments_traderpayment_add")
        response = self.client.post(path, form, follow=True)
        self.assertContains(response, "titularidad de la obligación de gestión requiere conciliación")
        self.assertFalse(TraderPayment.objects.exists())
        self.client.post(path, {**form, "id_user": self.user.pk})
        self.assertEqual(TraderPayment.objects.get().id_user_id, self.user.pk)
        self.assertEqual(len(mail.outbox), 0)
