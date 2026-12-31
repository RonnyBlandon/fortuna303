from contextlib import nullcontext
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import runpy

from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory, SimpleTestCase, override_settings

from applications.vps import mother_history as history
from applications.vps.tests import run_provider_mock
from fortuna_303.business_time import LOCAL_ZONE, business_date


ACCOUNT_ID = "10000000-0000-4000-8000-000000000001"
START = datetime(2026, 12, 1, tzinfo=UTC)
END = datetime(2026, 12, 29, tzinfo=UTC)
LIVE = {"MANUAL_SANDBOX": False, "PAYMENT_ENVIRONMENT": "live", "PAYMENTS_LIVE_MODE": True,
        "TRADING_BACKEND": "live", "SIMULATED_PAYPAL": False,
        "FORTUNA_SECRETS": {"METAAPI_MOTHER_ACCOUNT_ID": ACCOUNT_ID}}


@override_settings(**LIVE)
class MotherHistoryTests(SimpleTestCase):
    def test_reads_only_verified_connected_provider_and_maps_closed_position(self):
        remote = SimpleNamespace(id=ACCOUNT_ID, state="DEPLOYED", connection_status="CONNECTED",
                                 copy_factory_roles=["PROVIDER"], account_regions={"new-york": ACCOUNT_ID})
        deals = [
            {"id": "1", "positionId": "10", "time": START, "type": "DEAL_TYPE_BUY", "entryType": "DEAL_ENTRY_IN",
             "symbol": "EURUSD", "price": 1.1, "volume": 0.1, "profit": 0, "commission": -1, "swap": 0},
            {"id": "2", "positionId": "10", "time": datetime(2026, 12, 2, tzinfo=UTC), "type": "DEAL_TYPE_SELL",
             "entryType": "DEAL_ENTRY_OUT", "symbol": "EURUSD", "price": 1.2, "volume": 0.1, "profit": 50,
             "commission": -1, "swap": 0},
        ]

        async def rpc_request(account, request):
            self.assertEqual(account, ACCOUNT_ID)
            self.assertEqual(request["type"], "getDealsByTimeRange")
            request["accountId"] = ACCOUNT_ID
            return {"accountId": ACCOUNT_ID, "synchronizing": False, "deals": deals}

        rpc = SimpleNamespace(_websocket_client=SimpleNamespace(rpc_request=AsyncMock(side_effect=rpc_request)),
                              connect=AsyncMock(), wait_synchronized=AsyncMock(),
                              get_account_information=AsyncMock(return_value={"balance": 5000}), close=AsyncMock())
        remote.get_rpc_connection = Mock(return_value=rpc)
        api = SimpleNamespace(metatrader_account_api=SimpleNamespace(get_account=AsyncMock(return_value=remote)), close=Mock())
        with patch.object(history, "metaapi_client", return_value=api), patch.object(history, "timeout", side_effect=nullcontext):
            rows = run_provider_mock(history.read_mother_history(ACCOUNT_ID, START, END))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["symbol"], rows[0]["type"], rows[0]["profit"]), ("EURUSD", "Compra", 50.0))
        self.assertEqual(rows[0]["time"], datetime(2026, 12, 1, 18))
        api.metatrader_account_api.get_account.assert_awaited_once_with(ACCOUNT_ID)
        rpc.close.assert_awaited_once()
        api.close.assert_called_once()
        remote.copy_factory_roles = ["SUBSCRIBER"]
        remote.get_rpc_connection.reset_mock()
        with patch.object(history, "metaapi_client", return_value=api), patch.object(history, "timeout", side_effect=nullcontext):
            with self.assertRaises(ValueError):
                run_provider_mock(history.read_mother_history(ACCOUNT_ID, START, END))
        remote.get_rpc_connection.assert_not_called()

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "fortuna-linux-tests"}})
    def test_no_unconfigured_or_sandbox_request_and_only_success_cached(self):
        with patch.object(history, "read_mother_history", new_callable=AsyncMock, return_value=[]) as read, patch.object(history, "run", side_effect=run_provider_mock):
            with override_settings(FORTUNA_SECRETS={}):
                self.assertIsNone(history.mother_history(START, END))
            with override_settings(MANUAL_SANDBOX=True, PAYMENT_ENVIRONMENT="simulated", PAYMENTS_LIVE_MODE=False,
                                   TRADING_BACKEND="simulated", SIMULATED_PAYPAL=True):
                self.assertIsNone(history.mother_history(START, END))
            read.assert_not_called()
            cache.clear()
            self.assertEqual(history.mother_history(START, END), [])
            self.assertEqual(history.mother_history(START, END), [])
            read.assert_awaited_once()


class LinuxProductionConfigurationTests(SimpleTestCase):
    def test_proxy_header_requires_explicit_opt_in_and_mailer_uses_tls(self):
        synthetic = dict.fromkeys(("EMAIL", "PASS_EMAIL", "RECAPTCHA_PUBLIC_KEY", "RECAPTCHA_PRIVATE_KEY"), "synthetic")
        synthetic.update(FORTUNA_ENVIRONMENT="production", DB_NAME="fortuna_operativa", HOST="127.0.0.1", PORT="5432",
                         USER="synthetic", PASSWORD="synthetic", SECRET_KEY="synthetic-only-key-123456789012345678901234567890")
        def profile(flag=None):
            env = {"FORTUNA_SECRET_FILE": "fortuna-prod-synthetic.json"}
            if flag is not None:
                env["FORTUNA_TRUST_PROXY_HTTPS"] = flag
            with patch.dict("os.environ", env, clear=True), patch("fortuna_303.settings.secrets.read_secrets", return_value=synthetic), patch("django.db.backends.signals.connection_created.connect"):
                return runpy.run_module("fortuna_303.settings.prod")
        self.assertIsNone(profile()["SECURE_PROXY_SSL_HEADER"])
        enabled = profile("1")
        self.assertEqual(enabled["SECURE_PROXY_SSL_HEADER"], ("HTTP_X_FORWARDED_PROTO", "https"))
        self.assertTrue(enabled["SECURE_SSL_REDIRECT"] and enabled["SESSION_COOKIE_SECURE"])
        self.assertEqual(enabled["MAILERS"]["default"]["OPTIONS"]["host"], "smtp.gmail.com")
        self.assertTrue(enabled["MAILERS"]["default"]["OPTIONS"]["use_tls"])
        with override_settings(SECURE_PROXY_SSL_HEADER=enabled["SECURE_PROXY_SSL_HEADER"]):
            self.assertTrue(RequestFactory().get("/", HTTP_X_FORWARDED_PROTO="https").is_secure())
        with self.assertRaises(ImproperlyConfigured):
            profile("invalid")

    @override_settings(MANUAL_SANDBOX=False)
    def test_business_date_uses_honduras_even_when_utc_is_next_day(self):
        with patch("fortuna_303.business_time.business_now", return_value=datetime(2027, 1, 1, 0, 30, tzinfo=UTC).astimezone(LOCAL_ZONE)):
            self.assertEqual(business_date(), date(2026, 12, 31))
