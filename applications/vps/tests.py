from datetime import date, datetime
from unittest.mock import patch

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase
from django.urls import resolve, reverse

from applications.payments.models import VpsPayment
from applications.users.models import Level
from applications.users.tests import make_user

from .functions import decrypt_password, encrypt_password
from .models import ARCHIVED, AccountMt5, AccountOperation


KEY = Fernet.generate_key()
PASSWORD = "Synthetic-MT5-É81!"


def url(name, *args):
    return reverse(f"vps_app:{name}", args=args)


def operation(account, symbol="EURUSD"):
    return AccountOperation.objects.create(
        id_account_mt5=account, open_time=datetime(2026, 1, 1), close_time=datetime(2026, 1, 2),
        open_price=1, close_price="2", symbol=symbol, type="Compra",
        volume=1, commission=0, swap=0, profit=10,
    )


def run_provider_mock(coroutine):
    # Only the already-mocked provider coroutines complete without an event loop.
    # On Windows an asyncio loop needs a socketpair, blocked by the test runner.
    try:
        coroutine.send(None)
    except StopIteration as completed:
        return completed.value
    finally:
        coroutine.close()
    raise AssertionError("El proveedor simulado intentó esperar una operación externa.")


class Mt5SdkContractTests(SimpleTestCase):
    def test_collection_methods_match_installed_sdks(self):
        from metaapi_cloud_sdk.metaapi.metatrader_account_api import MetatraderAccountApi
        from metaapi_cloud_sdk.metaapi.provisioning_profile_api import ProvisioningProfileApi
        from metaapi_cloud_copyfactory_sdk.clients.copyfactory.configuration_client import ConfigurationClient
        from .simulated_trading import SimulatedMetaApi, SimulatedCopyFactory

        for real, simulated, method in (
            (ProvisioningProfileApi, SimulatedMetaApi, "get_provisioning_profiles_with_infinite_scroll_pagination"),
            (MetatraderAccountApi, SimulatedMetaApi, "get_accounts_with_infinite_scroll_pagination"),
            (ConfigurationClient, SimulatedCopyFactory, "get_strategies_with_infinite_scroll_pagination"),
        ):
            with self.subTest(method=method):
                self.assertTrue(callable(getattr(real, method, None)))
                self.assertTrue(callable(getattr(simulated, method, None)))


class Mt5CipherTests(SimpleTestCase):
    def test_decrypts_raw_and_legacy_fernet_representations(self):
        with patch.dict(settings.FORTUNA_SECRETS, {"KEY_TO_ENCRYPT_AND_DECRYPT": KEY}):
            token = encrypt_password(PASSWORD)
            for stored in (token, token.decode("ascii"), repr(token), 'b"' + token.decode("ascii") + '"'):
                with self.subTest(format=type(stored).__name__):
                    self.assertEqual(decrypt_password(stored), PASSWORD)

    def test_rejects_expressions_corruption_and_wrong_key(self):
        with patch.dict(settings.FORTUNA_SECRETS, {"KEY_TO_ENCRYPT_AND_DECRYPT": KEY}):
            token = encrypt_password(PASSWORD)
            for stored in (
                "b'' or __import__('builtins').print('synthetic')",
                repr(token) + " + b'other'", "b'\\x41'", "b'bad'", b"\xff",
                token[:10] + b"A" * len(token[10:]), Fernet(Fernet.generate_key()).encrypt(b"test"),
                Fernet(KEY).encrypt(b"\xff"), None, "A" * 801,
            ):
                with self.subTest(format=type(stored).__name__):
                    with self.assertRaises(InvalidToken):
                        decrypt_password(stored)


class Mt5AuthorizationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        level = Level.objects.create(account_level="0", min_balance=0, max_balance=1000, price=10)
        cls.owner = make_user(level, "owner@example.invalid")
        cls.other = make_user(level, "other@example.invalid")
        for user in (cls.owner, cls.other):
            user.subscriber = True
            user.save(update_fields=["subscriber"])
        cls.owned = AccountMt5.objects.create(
            id_user=cls.owner, login="111", server="Demo-A", password=repr(Fernet(KEY).encrypt(PASSWORD.encode())),
            id_client_metaapi="synthetic-owned", status="0", reconnect=True,
        )
        cls.foreign = AccountMt5.objects.create(
            id_user=cls.other, login="222", server="Demo-B", password="synthetic",
            id_client_metaapi="synthetic-foreign", status="0", reconnect=True,
        )
        cls.own_operation = operation(cls.owned)
        cls.foreign_operation = operation(cls.foreign, symbol="XAUUSD")

    def setUp(self):
        self.client.force_login(self.owner)
        runner = patch("applications.vps.metaapi.run", side_effect=run_provider_mock)
        runner.start()
        self.addCleanup(runner.stop)
        for attribute in ("delete_server_mt5", "create_server_mt5", "configure_copyfactory"):
            provider = patch(f"applications.vps.metaapi.{attribute}")
            setattr(self, attribute, provider.start())
            self.addCleanup(provider.stop)

    def test_foreign_delete_and_reconnect_fail_before_provider(self):
        self.assertEqual(self.client.get(url("delete_account_mt5", self.foreign.pk)).status_code, 404)
        self.assertEqual(self.client.post(url("delete_account_mt5", self.foreign.pk)).status_code, 404)
        self.assertEqual(self.client.post(url("reconnect_account_mt5_by_id", self.foreign.pk)).status_code, 404)
        self.delete_server_mt5.assert_not_called()
        self.create_server_mt5.assert_not_called()
        self.configure_copyfactory.assert_not_called()
        self.assertEqual(AccountMt5.objects.count(), 2)

    def test_panel_ignores_user_and_account_ids_in_request(self):
        with patch("applications.vps.views.trading_history", return_value=None):
            response = self.client.get(url("panel_user"), {
                "page3": "1", "id_user": self.other.pk, "pk": self.foreign.pk,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["symbol"] for row in response.json()["operations2"]], ["EURUSD"])

    def test_owned_delete_only_uses_target_and_preserves_operations(self):
        second = AccountMt5.objects.create(
            id_user=self.owner, login="333", server="Demo-A",
            id_client_metaapi="synthetic-second", status="1", reconnect=False,
        )
        with patch("applications.vps.views.active_buttons_time", return_value=True):
            response = self.client.post(url("delete_account_mt5", second.pk))
        self.assertEqual(response.status_code, 302)
        self.delete_server_mt5.assert_awaited_once_with("synthetic-second", login=second.login, server=second.server)
        second.refresh_from_db()
        self.assertEqual(second.status, ARCHIVED)
        self.assertFalse(AccountMt5.objects.get_account_mt5(self.owner.pk).filter(pk=second.pk).exists())
        self.assertEqual(AccountMt5.objects.get(pk=self.owned.pk).status, "0")
        self.assertEqual(AccountOperation.objects.count(), 2)

    def test_owned_archived_history_is_still_available_and_cannot_reconnect(self):
        with patch("applications.vps.views.active_buttons_time", return_value=True):
            self.assertEqual(self.client.post(url("delete_account_mt5", self.owned.pk)).status_code, 302)
        self.assertTrue(AccountOperation.objects.filter(pk=self.own_operation.pk, id_account_mt5=self.owned).exists())
        with patch("applications.vps.views.trading_history", return_value=None):
            response = self.client.get(url("panel_user"), {"page3": "1"})
        self.assertEqual([row["symbol"] for row in response.json()["operations2"]], ["EURUSD"])
        self.assertEqual(self.client.post(url("reconnect_account_mt5_by_id", self.owned.pk)).status_code, 404)
        self.create_server_mt5.assert_not_called()

    def test_duplicate_remote_reference_is_rejected_before_remote_delete(self):
        AccountMt5.objects.filter(pk=self.foreign.pk).update(id_client_metaapi=self.owned.id_client_metaapi)
        with patch("applications.vps.views.active_buttons_time", return_value=True):
            self.assertEqual(self.client.post(url("delete_account_mt5", self.owned.pk)).status_code, 302)
        self.delete_server_mt5.assert_not_called()
        self.assertEqual(AccountMt5.objects.get(pk=self.owned.pk).status, "0")

    def test_owned_reconnect_with_legacy_password(self):
        self.create_server_mt5.return_value = {"id": "synthetic-reconnected"}
        self.configure_copyfactory.return_value = True
        with patch.dict(settings.FORTUNA_SECRETS, {"KEY_TO_ENCRYPT_AND_DECRYPT": KEY}):
            response = self.client.post(url("reconnect_account_mt5_by_id", self.owned.pk))
        self.assertEqual(response.status_code, 302)
        self.create_server_mt5.assert_awaited_once()
        self.assertEqual(self.create_server_mt5.call_args.args[1:4], ("111", PASSWORD, "Demo-A"))
        self.configure_copyfactory.assert_awaited_once_with("synthetic-reconnected")
        self.owned.refresh_from_db()
        self.assertEqual((self.owned.status, self.owned.id_client_metaapi, self.owned.reconnect),
                         ("1", "synthetic-reconnected", False))
        self.assertEqual(AccountMt5.objects.get(pk=self.foreign.pk).id_client_metaapi, "synthetic-foreign")

    def test_manipulated_credentials_rejected_without_provider_call(self):
        AccountMt5.objects.filter(pk=self.owned.pk).update(password="b'' + __import__('builtins').bytes()")
        with patch.dict(settings.FORTUNA_SECRETS, {"KEY_TO_ENCRYPT_AND_DECRYPT": KEY}):
            response = self.client.post(url("reconnect_account_mt5_by_id", self.owned.pk))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(AccountMt5.objects.get(pk=self.owned.pk).status, "0")
        self.create_server_mt5.assert_not_called()
        self.configure_copyfactory.assert_not_called()

    def test_create_uses_session_owner_and_persists_long_unicode_password(self):
        AccountMt5.objects.filter(pk=self.owned.pk).update(status=ARCHIVED)
        self.create_server_mt5.return_value = {"id": "synthetic-new"}
        self.configure_copyfactory.return_value = True
        long_password = "🔐" * 128
        data = {"id_user": self.other.pk, "login": "1234", "password": long_password, "server": "Demo-A"}
        with patch.dict(settings.FORTUNA_SECRETS, {"KEY_TO_ENCRYPT_AND_DECRYPT": KEY}):
            response = self.client.post(url("add_account_mt5"), data)
            self.assertEqual(response.status_code, 302)
            account = AccountMt5.objects.get(id_client_metaapi="synthetic-new")
            self.assertEqual(account.id_user, self.owner)
            self.assertEqual(decrypt_password(account.password), long_password)
            self.assertEqual(self.client.post(url("add_account_mt5"), data).status_code, 302)
        self.create_server_mt5.assert_awaited_once()

    def test_create_cannot_reuse_another_users_linked_trading_login(self):
        AccountMt5.objects.filter(pk=self.owned.pk).update(status=ARCHIVED)
        response = self.client.post(url("add_account_mt5"), {
            "login": "00" + self.foreign.login, "server": self.foreign.server.lower(), "password": PASSWORD,
        })
        self.assertEqual(response.status_code, 302)
        self.create_server_mt5.assert_not_called()
        self.assertEqual(AccountMt5.objects.count(), 2)

    def test_unsubscribe_changes_only_session_owner_and_preserves_history(self):
        invoice = {"created_date": date(2026, 1, 1), "expiration": date(2026, 2, 1), "total": 10, "status": "Pagar"}
        own_invoice = VpsPayment.objects.create(id_user=self.owner, **invoice)
        other_invoice = VpsPayment.objects.create(id_user=self.other, **invoice)
        path = url("unsubscribe")
        self.assertEqual(self.client.get(path).status_code, 405)
        with patch("applications.vps.views.notify_subscription_cancelled") as notify:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.client.post(path, {"id_user": self.other.pk}).status_code, 302)
                self.assertEqual(self.client.post(path).status_code, 302)
            notify.assert_called_once()
            self.assertEqual(notify.call_args.args[0].pk, self.owner.pk)
            self.assertEqual(notify.call_args.args[1], "VPS + Copytrading")
        self.delete_server_mt5.assert_awaited_once_with(
            "synthetic-owned", login=self.owned.login, server=self.owned.server,
        )
        self.owner.refresh_from_db()
        self.other.refresh_from_db()
        own_invoice.refresh_from_db()
        other_invoice.refresh_from_db()
        self.assertFalse(self.owner.subscriber)
        self.assertTrue(self.other.subscriber)
        self.assertEqual((own_invoice.status, other_invoice.status), ("Cancelado", "Pagar"))
        self.assertEqual(AccountOperation.objects.count(), 2)

    def test_remote_delete_failure_keeps_subscription_and_local_account(self):
        self.delete_server_mt5.side_effect = TimeoutError
        self.assertEqual(self.client.post(url("unsubscribe")).status_code, 302)
        self.owner.refresh_from_db()
        self.owned.refresh_from_db()
        self.assertTrue(self.owner.subscriber)
        self.assertEqual(self.owned.status, "0")

    def test_mutating_methods_require_post_and_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        for path in (
            url("reconnect_account_mt5"), url("reconnect_account_mt5_by_id", self.owned.pk),
            "/reconnect-account-mt5/%3E", url("unsubscribe"), url("add_account_mt5"),
        ):
            self.assertEqual(client.get(path).status_code, 405)
            self.assertEqual(client.post(path).status_code, 403)
        self.assertEqual(client.post(url("delete_account_mt5", self.owned.pk)).status_code, 403)
        self.delete_server_mt5.assert_not_called()
        self.create_server_mt5.assert_not_called()

    def test_canonical_and_legacy_reconnect_routes(self):
        self.assertEqual(url("reconnect_account_mt5"), "/reconnect-account-mt5/")
        self.assertEqual(resolve("/reconnect-account-mt5/>").view_name, "vps_app:legacy_reconnect_account_mt5")
        self.assertEqual(resolve(url("reconnect_account_mt5_by_id", self.owned.pk)).kwargs, {"pk": self.owned.pk})
