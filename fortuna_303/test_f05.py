from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from django.core import mail
from django.db import DatabaseError, connection, connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from metaapi_cloud_sdk.clients.error_handler import NotFoundException
from metaapi_cloud_sdk.clients.metaapi import metaapi_websocket_client as sdk

from applications.payments.models import ForexPlanPayment, StockPlanPayment, TraderPayment, VpsPayment
from applications.users.models import Level, User
from applications.vps import metaapi
from applications.vps.models import ARCHIVED, AccountManagement, AccountMt5, AccountOperation, Mt5Action
from applications.vps.tests import run_provider_mock
from scripts_de_fortuna303 import bootstrap, funtions_panel_user as history, funtions_payment as billing

from .legacy_trader_fixtures import legacy_trader_ownership

FRIDAY = date(2026, 11, 6)
END = datetime(2026, 11, 6, 22, tzinfo=UTC)
START = history.trading_week(END)
CLOSE_SETTING = "15:00"  # Hora sintética para las pruebas de facturación.
CUTOFF = datetime(2026, 11, 6, 21, tzinfo=UTC)


def owner(label="owner", login="11", status="1"):
    level = Level.objects.create(account_level="0", min_balance=0, max_balance=1000, price=23)
    user = User.objects.create(
        email=f"{label}@example.invalid", name=label, last_name="Synthetic",
        is_active=True, subscriber=True, due_payments=False, level=level,
    )
    account = AccountMt5.objects.create(
        login=login, id_client_metaapi=f"synthetic-{label}", status=status,
        password="synthetic", server="Synthetic-Demo", id_user=user, reconnect=False,
    )
    return user, account


def row(account, position="101", **values):
    fields = {
        "id_account_mt5": account, "history_week": START.date(), "position_id": position,
        "open_time": datetime(2026, 11, 3, 10), "close_time": datetime(2026, 11, 4, 15),
        "open_price": 1.1, "close_price": "1.2", "type": "Compra", "symbol": "EURUSD",
        "volume": Decimal("0.10"), "commission": Decimal("-2.00"), "swap": Decimal("-1.00"),
        "profit": Decimal("15.00"),
    }
    return AccountOperation(**(fields | values))


def batch(*rows, ids=("1", "2")):
    return list(rows), list(ids), Decimal("100.00"), Decimal("0.00")


def sync(account, data, end=END):
    return history.operations_database(account, START, end, data)


def pay(model, user, expiration=FRIDAY, **values):
    fields = {
        "id_user": user, "status": "Pagado", "total": 10, "created_date": expiration - timedelta(days=7),
        "expiration": expiration,
    }
    return model.objects.create(**(fields | values))


def management(user, end=FRIDAY):
    return AccountManagement.objects.create(
        id_user=user, start_date=end - timedelta(days=5), end_date=end, start_balance=100, net_profit=40,
    )


class HistoryTests(TestCase):
    def setUp(self):
        self.user, self.account = owner()

    def test_valid_repeated_and_stale_snapshots_preserve_previous_weeks(self):
        previous = row(self.account, history_week=START.date() - timedelta(days=7))
        previous.save()
        self.assertTrue(sync(self.account, batch(row(self.account))))
        self.assertTrue(sync(self.account, batch(row(self.account)), END + timedelta(minutes=1)))
        self.assertFalse(sync(self.account, batch(row(self.account, profit=Decimal(50)))))
        self.assertEqual(AccountOperation.objects.count(), 2)
        self.assertEqual(AccountOperation.objects.get(pk=previous.pk).profit, 15)
        summary = AccountManagement.objects.get(id_user=self.user)
        self.assertEqual((summary.start_balance, summary.net_profit), (88, 12))

    def test_empty_synchronized_batch_on_new_week_creates_zero_summary(self):
        self.assertTrue(sync(self.account, batch(ids=())))
        self.assertEqual(AccountManagement.objects.get(id_user=self.user).net_profit, 0)
        self.assertFalse(AccountOperation.objects.exists())

    def test_empty_or_partial_batch_cannot_erase_previously_seen_deals(self):
        sync(self.account, batch(row(self.account)))
        for truncated in (batch(ids=()), batch(row(self.account), ids=("2",))):
            with self.subTest(truncated=truncated), self.assertRaises(ValueError):
                sync(self.account, truncated, END + timedelta(minutes=1))
        self.assertEqual(AccountOperation.objects.get().profit, 15)
        self.assertEqual(AccountManagement.objects.get().net_profit, 12)

    def test_legacy_row_is_adopted_once_by_unique_opening(self):
        legacy = row(self.account, history_week=None, position_id=None)
        legacy.save()
        self.assertTrue(sync(self.account, batch(row(self.account))))
        legacy.refresh_from_db()
        self.assertEqual((legacy.position_id, legacy.history_week), ("101", START.date()))
        self.assertEqual(AccountOperation.objects.count(), 1)

    def test_empty_response_cannot_discard_legacy_row(self):
        legacy = row(self.account, history_week=None, position_id=None)
        legacy.save()
        with self.assertRaises(ValueError):
            sync(self.account, batch(ids=()))
        self.assertIsNone(AccountOperation.objects.get(pk=legacy.pk).position_id)

    def test_ownership_and_archival_are_rechecked_after_fetch(self):
        _, foreign = owner("other", "22")
        row(foreign).save()
        with self.assertRaises(ValueError):
            sync(self.account, batch(row(foreign)))
        AccountMt5.objects.filter(pk=self.account.pk).update(status=ARCHIVED)
        self.assertFalse(sync(self.account, batch(row(self.account))))
        self.assertEqual(list(AccountOperation.objects.values_list("id_account_mt5_id", flat=True)), [foreign.pk])

    def test_insertion_error_and_partial_insert_roll_back_everything(self):
        sync(self.account, batch(row(self.account)))
        upsert = AccountOperation.objects.update_or_create
        for fail_on in (1, 3):
            calls = 0

            def fail_insert(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == fail_on:
                    raise DatabaseError("synthetic write error")
                return upsert(*args, **kwargs)

            with self.subTest(fail_on=fail_on):
                with patch.object(AccountOperation.objects, "update_or_create", side_effect=fail_insert):
                    with self.assertRaises(DatabaseError):
                        sync(
                            self.account, batch(
                                row(self.account, profit=Decimal(50)), row(self.account, "102"), row(self.account, "103"),
                            ),
                            END + timedelta(minutes=1),
                        )
                self.assertEqual(list(AccountOperation.objects.values_list("profit", flat=True)), [15])
                self.assertEqual(AccountManagement.objects.get().net_profit, 12)
                self.account.refresh_from_db()
                self.assertEqual(self.account.history_synced_at, END.replace(tzinfo=None))

    def test_a_billed_summary_is_preserved_when_later_deals_arrive(self):
        sync(self.account, batch(row(self.account)))
        summary = AccountManagement.objects.get()
        pay(TraderPayment, self.user, id_management=summary, total=6, status="Pagar")
        with self.assertLogs(history.logger, level="WARNING"):
            sync(self.account, batch(row(self.account, profit=Decimal(30))), END + timedelta(minutes=1))
        summary.refresh_from_db()
        self.assertEqual(summary.net_profit, 12)
        self.assertEqual(AccountOperation.objects.get().profit, 30)

    def test_history_job_continues_after_network_failure_and_skips_archived(self):
        _, foreign = owner("other", "22")
        _, archived = owner("archived", "33", ARCHIVED)
        row(archived).save()

        async def provider(account, start, end):
            if account.pk == self.account.pk:
                raise OSError("synthetic network failure")
            return batch(ids=())

        with (patch.object(history, "run", side_effect=run_provider_mock),
              patch.object(history, "list_orders_deals", side_effect=provider) as read,
              self.assertLogs(history.logger, level="ERROR")):
            self.assertEqual(history.history_and_profit(), 1)
        self.assertEqual({call.args[0].pk for call in read.call_args_list}, {self.account.pk, foreign.pk})
        self.assertEqual(AccountOperation.objects.get().id_account_mt5_id, archived.pk)
        self.assertEqual(AccountManagement.objects.get().id_user_id, foreign.id_user_id)


def deal(ticket, *, closing=False, **values):
    return {
        "id": ticket, "positionId": "101", "symbol": "EURUSD", "price": 1.1, "volume": 0.1,
        "type": "DEAL_TYPE_SELL" if closing else "DEAL_TYPE_BUY",
        "entryType": history.CLOSE if closing else history.OPEN,
        "time": START + timedelta(days=3 if closing else 2), "commission": -1,
        "profit": 10 if closing else 0,
    } | values


def page(*deals, **values):
    return {"accountId": "synthetic-id", "synchronizing": False, "deals": list(deals)} | values


class ProviderContractTests(SimpleTestCase):
    def setUp(self):
        self.account = SimpleNamespace(pk=1, id_client_metaapi="synthetic-id")
        self.remote = SimpleNamespace(id="synthetic-id", account_regions={"synthetic-region": "synthetic-id"})
        self.by_time = AsyncMock()
        self.by_position = AsyncMock()
        self.rpc = SimpleNamespace(
            get_account_information=AsyncMock(return_value={"balance": 100}),
            _websocket_client=SimpleNamespace(rpc_request=AsyncMock(side_effect=self.request)),
        )

    async def request(self, account_id, request):
        request["accountId"] = account_id
        if request["type"] == "getDealsByTimeRange":
            return await self.by_time(request)
        return await self.by_position(request)

    def read(self):
        return run_provider_mock(history.build_batch(self.rpc, self.account, START, END, remote=self.remote))

    def test_pagination_and_multiple_closes_preserve_total_and_direction(self):
        self.by_time.side_effect = [
            page(deal("1", volume=0.2), deal("2", closing=True)), page(deal("3", closing=True, profit=20)),
        ]
        with patch.object(history, "PAGE_SIZE", 2):
            rows, seen, balance, _ = self.read()
        self.assertEqual((seen, balance), (["1", "2", "3"], 100))
        self.assertEqual((rows[0].volume, rows[0].commission, rows[0].profit, rows[0].type),
                         (Decimal("0.20"), -3, 30, "Compra"))
        self.assertEqual(self.by_time.await_args_list[1].args[0]["offset"], 2)

    def test_empty_synchronized_page_is_distinct_from_failed_response(self):
        self.by_time.return_value = page()
        self.assertEqual(self.read()[:2], ([], []))
        for invalid in (None, {"deals": []}, page(synchronizing=True), page(accountId="synthetic-other")):
            self.by_time.return_value = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.read()

    def test_malformed_or_unpaired_trades_reject_whole_batch(self):
        for invalid in (
            page(deal("1", price=float("nan"))),
            page(deal("1"), deal("1", closing=True)),
            page(deal("1"), deal("2", closing=True, time=END)),
            page(deal("1", symbol=""), deal("2", closing=True)),
            page(deal("1"), deal("2", closing=True, entryType="DEAL_ENTRY_INOUT")),
        ):
            self.by_time.return_value = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.read()
        closing = deal("2", closing=True)
        self.by_time.return_value = page(closing)
        self.by_position.return_value = page(closing)
        with self.assertRaises(ValueError):
            self.read()

    def test_position_opened_before_period_uses_verified_opening(self):
        earlier = deal("1", time=START - timedelta(days=2))
        closing = deal("2", closing=True)
        self.by_time.return_value = page(closing)
        self.by_position.return_value = page(earlier, closing)
        rows, *_ = self.read()
        self.assertEqual(rows[0].open_time, history.local_time(earlier["time"]))
        self.assertEqual(rows[0].commission, -2)

    def test_missing_empty_and_foreign_ids_reject_both_history_queries(self):
        for invalid in ({"synchronizing": False, "deals": []}, page(accountId=""), page(accountId="foreign")):
            with self.subTest(response=invalid):
                self.by_time.return_value = invalid
                with self.assertRaises(ValueError):
                    self.read()
                self.by_time.return_value = page(deal("2", closing=True))
                self.by_position.return_value = invalid
                with self.assertRaises(ValueError):
                    self.read()

    def test_installed_sdk_routes_the_rpc_and_public_methods_strip_identity(self):
        primary = "synthetic-id"
        replica = "synthetic-replica"
        region = "synthetic-region"
        remote = SimpleNamespace(id=primary, account_regions={"primary": primary, region: replica})
        client = object.__new__(sdk.MetaApiWebsocketClient)
        client._accounts_by_replica_id = {primary: primary}
        client._account_replicas = {primary: {region: replica}}
        client._latency_service = SimpleNamespace(get_active_account_instances=Mock(return_value=[f"{primary}:{region}:0"]))
        client.get_account_region = Mock(return_value=region)
        client._refresh_account_region = Mock()
        client._socket_instances_by_accounts = {0: {replica: 0}}
        client._socket_instances = {region: {0: [{"resolved": True}]}}
        client._application = "MetaApi"
        client._request_timeout = 1
        client._retries = 0
        client._logger = Mock()
        response = page(accountId=replica)
        sent = []

        async def emit(event, request):
            sent.append((event, request.copy()))

        async def wait_for(future, timeout):
            return response

        socket = {"requestResolves": {}, "socket": SimpleNamespace(emit=emit)}
        client._get_socket_instance_by_account = Mock(return_value=socket)
        rpc = SimpleNamespace(_websocket_client=client)
        with patch.object(sdk.asyncio, "Future", Mock), patch.object(sdk.asyncio, "wait_for", side_effect=wait_for):
            self.assertEqual(
                run_provider_mock(client.get_deals_by_time_range(primary, START, END)),
                {"synchronizing": False, "deals": []},
            )
            self.assertEqual(
                run_provider_mock(client.get_deals_by_position(primary, "101")),
                {"synchronizing": False, "deals": []},
            )
            self.assertEqual(run_provider_mock(history.request_deals(rpc, remote, "getDealsByPosition")), [])
            response = page(accountId=primary)
            with self.assertRaises(ValueError):
                run_provider_mock(history.request_deals(rpc, remote, "getDealsByTimeRange"))
            response = page(accountId=replica)
            with self.assertRaises(ValueError):
                run_provider_mock(history.request_deals(rpc, self.remote, "getDealsByTimeRange"))
        self.assertEqual({request["accountId"] for _, request in sent}, {replica})

    def test_foreign_identity_is_rejected_before_removal(self):
        remote = SimpleNamespace(id="synthetic-id", login="22", server="Synthetic-Demo", remove=AsyncMock())
        api = SimpleNamespace(
            metatrader_account_api=SimpleNamespace(get_account=AsyncMock(return_value=remote)), close=Mock(),
        )
        with (patch.object(metaapi, "metaapi_client", return_value=api),
              patch.object(metaapi, "timeout", side_effect=nullcontext), self.assertRaises(ValueError)):
            run_provider_mock(metaapi.delete_server_mt5(remote.id, login="11", server="Synthetic-Demo"))
        remote.remove.assert_not_called()
        api.close.assert_called_once()

    def test_remote_absence_requires_a_not_found_response(self):
        get_account = AsyncMock(side_effect=NotFoundException("synthetic"))
        api = SimpleNamespace(metatrader_account_api=SimpleNamespace(get_account=get_account), close=Mock())
        with (patch.object(metaapi, "metaapi_client", return_value=api),
              patch.object(metaapi, "timeout", side_effect=nullcontext)):
            self.assertTrue(run_provider_mock(metaapi.remote_account_absent("synthetic-id")))
            get_account.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                run_provider_mock(metaapi.remote_account_absent("synthetic-id"))

    def test_copyfactory_confirms_subscriber_configuration_by_reading_it_back(self):
        remote = SimpleNamespace(id="synthetic-id", name="Synthetic", copy_factory_roles=["SUBSCRIBER"])
        api = SimpleNamespace(
            metatrader_account_api=SimpleNamespace(
                get_account=AsyncMock(return_value=remote),
                get_accounts_with_infinite_scroll_pagination=AsyncMock(return_value=[SimpleNamespace(id="synthetic-master")]),
            ),
            close=Mock(),
        )
        subscriber = {"_id": remote.id, "subscriptions": [{"strategyId": "synthetic-strategy", "multiplier": 1}]}
        configuration = SimpleNamespace(
            get_strategies_with_infinite_scroll_pagination=AsyncMock(return_value=[{"accountId": "synthetic-master", "_id": "synthetic-strategy"}]),
            update_subscriber=AsyncMock(), get_subscriber=AsyncMock(return_value=subscriber),
        )
        with (patch.object(metaapi, "metaapi_client", return_value=api),
              patch.object(metaapi, "CopyFactory", return_value=SimpleNamespace(configuration_api=configuration)),
              patch.object(metaapi, "timeout", side_effect=nullcontext)):
            self.assertTrue(run_provider_mock(metaapi.configure_copyfactory(remote.id)))
            configuration.get_subscriber.assert_awaited_once_with(remote.id)
            configuration.get_subscriber.return_value = {"_id": remote.id, "subscriptions": []}
            with self.assertRaises(ValueError):
                run_provider_mock(metaapi.configure_copyfactory(remote.id))


class BillingTests(TestCase):
    def setUp(self):
        self.user, self.account = owner()

    def test_twice_daily_creates_each_renewal_once_and_retains_legacy_paid_row(self):
        vps = pay(VpsPayment, self.user)
        pay(ForexPlanPayment, self.user, plan_type="inicio")
        pay(ForexPlanPayment, self.user, plan_type="elevate")
        pay(StockPlanPayment, self.user)
        with (patch.object(billing, "business_now", return_value=END.astimezone(history.LOCAL_ZONE)),
              self.captureOnCommitCallbacks(execute=True)):
            self.assertEqual(billing.run_twice_daily(), 0)
            self.assertEqual(billing.run_twice_daily(), 0)
        self.assertEqual(len(mail.outbox), 4)
        vps.refresh_from_db()
        self.assertEqual((vps.status, vps.transaction_id), ("Pagado", ""))
        for model, expected in ((VpsPayment, [23]), (ForexPlanPayment, [87, 97]), (StockPlanPayment, [797])):
            pending = model.objects.filter(status="Pagar")
            self.assertEqual(list(pending.order_by("total").values_list("total", flat=True)), expected)
            self.assertTrue(all(p.created_date == FRIDAY for p in pending))
        self.assertEqual(StockPlanPayment.objects.get(status="Pagar").expiration, date(2027, 11, 6))

    def test_friday_bills_a_week_once_and_does_not_bill_archived_account(self):
        sync(self.account, batch(row(self.account, profit=Decimal(43))))
        old_user, _ = owner("archived", "22", ARCHIVED)
        management(old_user)
        with (override_settings(WEEKLY_TRADING_CLOSE=CLOSE_SETTING),
              patch.object(billing, "business_now", return_value=END.astimezone(history.LOCAL_ZONE)),
              self.captureOnCommitCallbacks(execute=True)):
            self.assertEqual(billing.run_friday(), 0)
            self.assertEqual(billing.run_friday(), 0)
        payment = TraderPayment.objects.get()
        self.assertEqual((payment.id_user_id, payment.total, payment.status), (self.user.pk, 20, "Pagar"))
        self.assertEqual(len(mail.outbox), 1)

    def test_friday_job_can_retry_the_same_period_before_the_next_week(self):
        sync(self.account, batch(row(self.account, profit=Decimal(43))))
        saturday = END.astimezone(history.LOCAL_ZONE) + timedelta(days=1)
        with (override_settings(WEEKLY_TRADING_CLOSE=CLOSE_SETTING),
              patch.object(billing, "business_now", return_value=saturday)):
            self.assertEqual(billing.run_friday(), 0)
        self.assertEqual(TraderPayment.objects.get().expiration, FRIDAY)

    def test_trader_threshold_uses_distinct_owned_weeks(self):
        other, _ = owner("other", "22")
        first = management(self.user, FRIDAY - timedelta(days=14))
        foreign = management(other, FRIDAY - timedelta(days=7))
        for summary in (first, first):
            pay(
                TraderPayment, self.user, expiration=summary.end_date, created_date=summary.start_date,
                status="Pagar", id_management=summary,
            )
        with legacy_trader_ownership():
            pay(TraderPayment, self.user, expiration=foreign.end_date, created_date=foreign.start_date,
                status="Pagar", id_management=foreign)
        self.assertFalse(billing.has_overdue_debt(self.user, Mt5Action.Kind.TRADER, FRIDAY))
        second = management(self.user)
        pay(TraderPayment, self.user, created_date=second.start_date, status="Pagar", id_management=second)
        self.assertTrue(billing.has_overdue_debt(self.user, Mt5Action.Kind.TRADER, FRIDAY))

    def test_vps_grace_boundary_and_previously_paid_period(self):
        paid_until = FRIDAY - timedelta(days=5)
        next_expiration = date(2026, 12, 1)
        pay(VpsPayment, self.user, paid_until)
        pay(VpsPayment, self.user, next_expiration, created_date=paid_until, status="Pagar")
        self.assertFalse(billing.has_overdue_debt(self.user, Mt5Action.Kind.VPS, paid_until))
        self.assertFalse(billing.has_overdue_debt(self.user, Mt5Action.Kind.VPS, FRIDAY))
        tomorrow = FRIDAY + timedelta(days=1)
        self.assertTrue(billing.has_overdue_debt(self.user, Mt5Action.Kind.VPS, tomorrow))
        pay(VpsPayment, self.user, next_expiration, created_date=paid_until)
        self.assertFalse(billing.has_overdue_debt(self.user, Mt5Action.Kind.VPS, tomorrow))

    def test_failed_invoice_insert_does_not_send_notification_and_can_retry(self):
        pay(VpsPayment, self.user)
        with patch.object(VpsPayment.objects, "create", side_effect=DatabaseError):
            with self.captureOnCommitCallbacks(execute=True), self.assertRaises(DatabaseError):
                billing.add_renewals(self.user.pk, VpsPayment, FRIDAY)
        self.assertEqual(len(mail.outbox), 0)
        with self.captureOnCommitCallbacks(execute=True):
            billing.add_renewals(self.user.pk, VpsPayment, FRIDAY)
        self.assertEqual(VpsPayment.objects.filter(status="Pagar").count(), 1)
        self.assertEqual(len(mail.outbox), 1)


@override_settings(WEEKLY_TRADING_CLOSE=CLOSE_SETTING)
class WeeklyClosingTests(TestCase):
    def setUp(self):
        self.user, self.account = owner()

    def friday(self, now=END):
        with patch.object(billing, "business_now", return_value=now.astimezone(history.LOCAL_ZONE)):
            return billing.run_friday()

    def test_friday_waits_until_after_the_authorized_cutoff(self):
        sync(self.account, batch(row(self.account)), CUTOFF - timedelta(minutes=1))
        self.assertEqual(self.friday(CUTOFF - timedelta(seconds=1)), 0)
        self.assertEqual(self.friday(CUTOFF), 0)
        self.assertFalse(TraderPayment.objects.exists())

    def test_missing_or_invalid_cutoff_fails_closed(self):
        sync(self.account, batch(row(self.account)))
        for value in (None, "", "24:00", "15:00-06:00"):
            with self.subTest(value=value), override_settings(WEEKLY_TRADING_CLOSE=value):
                with self.assertLogs(billing.logger, level="ERROR") as logs:
                    self.assertEqual(self.friday(), 1)
                self.assertIn("Configure WEEKLY_TRADING_CLOSE", logs.output[0])
                self.assertFalse(TraderPayment.objects.exists())

    def test_missing_previous_week_and_exact_cutoff_checkpoints_are_insufficient(self):
        summary = management(self.user)
        summary.source_account = self.account
        summary.save(update_fields=["source_account"])
        for checkpoint in (None, END - timedelta(days=7), CUTOFF):
            with self.subTest(checkpoint=checkpoint):
                AccountMt5.objects.filter(pk=self.account.pk).update(
                    history_synced_at=checkpoint.replace(tzinfo=None) if checkpoint else None,
                )
                with self.assertLogs(billing.logger, level="WARNING") as logs:
                    self.assertEqual(self.friday(), 1)
                self.assertIn(str(FRIDAY), logs.output[0])
                self.assertFalse(TraderPayment.objects.exists())

    def test_another_account_cannot_certify_the_users_summary(self):
        other, foreign = owner("other", "22")
        other.is_active = False
        other.save(update_fields=["is_active"])
        sync(self.account, batch(row(self.account)))
        AccountManagement.objects.filter(id_user=self.user).update(source_account=foreign)
        with self.assertLogs(billing.logger, level="WARNING"):
            self.assertEqual(self.friday(), 1)
        self.assertFalse(TraderPayment.objects.exists())

    def test_pending_action_or_new_remote_link_requires_final_sync(self):
        sync(self.account, batch(row(self.account)))
        action = Mt5Action.objects.create(
            user=self.user, account=self.account, kind=Mt5Action.Kind.RECONNECT,
            login=self.account.login, server=self.account.server,
        )
        for finished_at in (None, END.replace(tzinfo=None) + timedelta(minutes=1)):
            Mt5Action.objects.filter(pk=action.pk).update(finished_at=finished_at)
            with self.subTest(finished_at=finished_at), self.assertLogs(billing.logger, level="WARNING"):
                self.assertEqual(self.friday(END + timedelta(minutes=2)), 1)
            self.assertFalse(TraderPayment.objects.exists())

    def test_new_trader_suspension_waits_for_final_history(self):
        for days in (7, 14):
            summary = management(self.user, FRIDAY - timedelta(days=days))
            pay(TraderPayment, self.user, expiration=summary.end_date, created_date=summary.start_date,
                id_management=summary, status="Pagar")
        sync(self.account, batch(row(self.account)), CUTOFF)
        with patch.object(metaapi, "delete_server_mt5") as remove, self.assertLogs(billing.logger, level="WARNING"):
            self.assertEqual(self.friday(), 1)
        remove.assert_not_called()
        self.assertFalse(Mt5Action.objects.exists())
        self.assertEqual(TraderPayment.objects.count(), 2)

    def test_retry_after_valid_post_cutoff_sync_bills_once_from_final_profit(self):
        sync(self.account, batch(row(self.account)), CUTOFF - timedelta(minutes=1))
        with self.assertLogs(billing.logger, level="WARNING"):
            self.assertEqual(self.friday(), 1)
        self.assertFalse(TraderPayment.objects.exists())
        self.assertTrue(sync(self.account, batch(row(self.account, profit=Decimal(43)))))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.friday(), 0)
            self.assertEqual(self.friday(), 0)
        invoice = TraderPayment.objects.get()
        self.assertEqual((invoice.total, invoice.created_date, invoice.expiration), (20, START.date(), FRIDAY))
        self.assertEqual(len(mail.outbox), 1)

    def test_later_results_and_failed_sync_preserve_existing_invoice(self):
        sync(self.account, batch(row(self.account)))
        summary = AccountManagement.objects.get(id_user=self.user)
        invoice = pay(
            TraderPayment, self.user, id_management=summary, created_date=START.date(),
            total=6, payment_method="Paypal", transaction_id="synthetic-legacy-reference",
        )
        before = TraderPayment.objects.filter(pk=invoice.pk).values().get()
        with self.assertLogs(history.logger, level="WARNING"):
            self.assertTrue(sync(self.account, batch(row(self.account, profit=Decimal(43))), END + timedelta(minutes=1)))
        with self.assertRaises(ValueError):
            sync(self.account, batch(ids=()), END + timedelta(minutes=2))
        self.assertEqual(self.friday(END + timedelta(minutes=3)), 0)
        self.assertEqual(TraderPayment.objects.count(), 1)
        self.assertEqual(TraderPayment.objects.filter(pk=invoice.pk).values().get(), before)
        summary.refresh_from_db()
        self.assertEqual(summary.net_profit, 12)


class PostgresConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.user, self.account = owner()

    def concurrently(self, operation):
        barrier = Barrier(2, timeout=10)

        def worker(index):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid, = cursor.fetchone()
                barrier.wait()
                return pid, operation(index)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(worker, range(2)))
        self.assertNotEqual(results[0][0], results[1][0])
        return [result for _, result in results]

    def test_concurrent_history_writers_keep_one_row_and_newest_snapshot(self):
        def write(index):
            account = AccountMt5.objects.get(pk=self.account.pk)
            return sync(account, batch(row(account, profit=Decimal(15 + index))), END + timedelta(seconds=index))

        self.assertIn(True, self.concurrently(write))
        self.assertEqual(AccountOperation.objects.get().profit, 16)
        self.assertEqual(AccountManagement.objects.get().net_profit, 13)

    def test_concurrent_jobs_issue_one_invoice_and_one_notification(self):
        pay(VpsPayment, self.user)
        with patch.object(billing, "notify") as notice:
            self.concurrently(lambda _: billing.add_renewals(self.user.pk, VpsPayment, FRIDAY))
        self.assertEqual(VpsPayment.objects.filter(status="Pagar").count(), 1)
        notice.assert_called_once()

    @override_settings(WEEKLY_TRADING_CLOSE=CLOSE_SETTING)
    def test_concurrent_weekly_closing_issues_one_management_invoice(self):
        sync(self.account, batch(row(self.account, profit=Decimal(43))))
        with (patch.object(billing, "business_now", return_value=END.astimezone(history.LOCAL_ZONE)),
              patch.object(billing, "notify") as notice):
            self.assertEqual(self.concurrently(lambda _: billing.run_friday()), [0, 0])
        self.assertEqual(TraderPayment.objects.get().total, 20)
        notice.assert_called_once()

    def test_concurrent_suspensions_issue_only_one_remote_delete(self):
        pay(VpsPayment, self.user, FRIDAY - timedelta(days=6), status="Pagar")
        looked_up = Event()

        async def remove(*args, **kwargs):
            self.assertTrue(looked_up.wait(10))

        async def lookup(*args):
            looked_up.set()
            return False

        with (patch.object(metaapi, "run", side_effect=run_provider_mock),
              patch.object(metaapi, "delete_server_mt5", side_effect=remove) as removal,
              patch.object(metaapi, "remote_account_absent", side_effect=lookup) as lookup_mock,
              self.assertLogs(metaapi.logger, level="WARNING")):
            results = self.concurrently(lambda _: billing.suspend_user(self.user.pk, Mt5Action.Kind.VPS, FRIDAY))
        self.assertCountEqual(results, [True, False])
        removal.assert_awaited_once()
        lookup_mock.assert_awaited_once()
        self.assertEqual(AccountMt5.objects.get(pk=self.account.pk).status, "0")
        self.assertEqual(Mt5Action.objects.filter(finished_at__isnull=False).count(), 1)

    def test_suspension_commits_intent_before_network_and_recovers_after_local_failure(self):
        pay(VpsPayment, self.user, FRIDAY - timedelta(days=6), status="Pagar")
        row(self.account).save()
        real_save = AccountMt5.save

        async def delete(*args, **kwargs):
            self.assertTrue(connection.get_autocommit())
            action = Mt5Action.objects.get()
            self.assertIsNone(action.finished_at)
            self.assertEqual(action.previous_remote_id, self.account.id_client_metaapi)

        with (patch.object(metaapi, "run", side_effect=run_provider_mock),
              patch.object(metaapi, "delete_server_mt5", side_effect=delete) as removal,
              patch.object(metaapi, "remote_account_absent", return_value=True) as lookup):
            with patch.object(AccountMt5, "save", side_effect=DatabaseError):
                with self.assertRaises(DatabaseError):
                    billing.suspend_user(self.user.pk, Mt5Action.Kind.VPS, FRIDAY)
            self.assertIs(AccountMt5.save, real_save)
            self.account.refresh_from_db()
            self.assertEqual(self.account.status, "1")
            self.assertIsNone(Mt5Action.objects.get().finished_at)
            self.assertTrue(billing.suspend_user(self.user.pk, Mt5Action.Kind.VPS, FRIDAY))
            self.assertTrue(billing.suspend_user(self.user.pk, Mt5Action.Kind.VPS, FRIDAY))
        self.account.refresh_from_db()
        self.assertEqual(self.account.status, "0")
        self.assertEqual(AccountOperation.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        removal.assert_awaited_once()
        lookup.assert_awaited_once()

    def test_ambiguous_timeout_does_not_repeat_delete_and_paid_debt_enables_reconnect(self):
        invoice = pay(VpsPayment, self.user, FRIDAY - timedelta(days=6), status="Pagar")
        with (patch.object(metaapi, "run", side_effect=run_provider_mock),
              patch.object(metaapi, "delete_server_mt5", side_effect=TimeoutError) as removal,
              patch.object(metaapi, "remote_account_absent", side_effect=[False, True]) as lookup,
              self.assertLogs(metaapi.logger, level="WARNING")):
            self.assertFalse(billing.suspend_user(self.user.pk, Mt5Action.Kind.VPS, FRIDAY))
            self.assertFalse(billing.suspend_user(self.user.pk, Mt5Action.Kind.VPS, FRIDAY))
            invoice.status = "Pagado"
            invoice.save(update_fields=["status"])
            self.assertTrue(billing.suspend_user(self.user.pk, Mt5Action.Kind.VPS, FRIDAY))
        removal.assert_awaited_once()
        self.assertEqual(lookup.await_count, 2)
        self.account.refresh_from_db()
        self.user.refresh_from_db()
        self.assertEqual(self.account.status, "0")
        self.assertTrue(self.account.reconnect)
        self.assertFalse(self.user.due_payments)

    def test_ambiguous_create_reserves_login_without_logging_credentials(self):
        self.account.status = ARCHIVED
        self.account.save(update_fields=["status"])
        request = SimpleNamespace(user=self.user)
        password = "synthetic-never-in-log"
        with (patch.object(metaapi, "run", side_effect=run_provider_mock),
              patch.object(metaapi, "create_server_mt5", side_effect=TimeoutError(password)) as create,
              patch.object(metaapi, "delete_server_mt5") as removal,
              self.assertLogs(metaapi.logger, level="WARNING") as records):
            self.assertFalse(metaapi.provision_mt5(self.user, "44", password, "Synthetic-Demo", request))
            self.assertFalse(metaapi.provision_mt5(self.user, "44", password, "Synthetic-Demo", request))
        action = Mt5Action.objects.get()
        self.assertIsNone(action.finished_at)
        self.assertEqual(create.await_args.kwargs["tag"], f"fortuna-{action.pk.hex}")
        create.assert_awaited_once()
        removal.assert_not_called()
        self.assertNotIn(password, " ".join(records.output))
        self.assertNotIn(password, repr(action.__dict__))

    def test_copyfactory_error_preserves_remote_reference_for_reconciliation(self):
        self.account.status = ARCHIVED
        self.account.save(update_fields=["status"])
        request = SimpleNamespace(user=self.user)
        with (patch.object(metaapi, "run", side_effect=run_provider_mock),
              patch.object(metaapi, "create_server_mt5", return_value={"id": "synthetic-new"}),
              patch.object(metaapi, "configure_copyfactory", side_effect=OSError("synthetic")),
              patch.object(metaapi, "delete_server_mt5") as removal,
              self.assertLogs(metaapi.logger, level="WARNING")):
            self.assertFalse(metaapi.provision_mt5(self.user, "44", "synthetic", "Synthetic-Demo", request))
        removal.assert_not_called()
        self.assertEqual(Mt5Action.objects.get(finished_at__isnull=True).remote_id, "synthetic-new")
        self.assertEqual(AccountMt5.objects.count(), 1)


class BootstrapTests(SimpleTestCase):
    def test_jobs_require_explicit_operational_profile(self):
        with patch.dict("os.environ", {}, clear=True), patch("builtins.print"):
            self.assertEqual(bootstrap.run_job("funtions_payment", "run_twice_daily"), 2)

    def test_test_profile_cannot_be_used_to_launch_a_standalone_job(self):
        with patch("builtins.print"):
            self.assertEqual(bootstrap.run_job("funtions_payment", "run_twice_daily"), 2)
