from collections import namedtuple
from contextlib import closing
from datetime import datetime, timedelta
from functools import partial
from types import SimpleNamespace
from uuid import UUID

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import connection, transaction
from metaapi_cloud_sdk.clients.error_handler import NotFoundException

from .models import Mt5Action
from .service_environment import SIMULATED_REMOTE_PREFIX, require_remote, service_user_allowed


DEMO_SERVER = "Fortuna-Demo"
DEMO_PASSWORD = "fortuna-demo"
PROVIDER_ID = "fortuna-demo-provider"
STRATEGY_ID = "fortuna-demo-strategy"
TERMINAL_FIELDS = (
    "time type entry position_id symbol price volume profit magic commission swap "
    "external_id order time_msc ticket reason comment fee"
)
TerminalDeal = namedtuple("TerminalDeal", TERMINAL_FIELDS)


def fault(stage):
    if settings.SANDBOX_TRADING_FAULT == stage:
        raise ConnectionError(f"Error simulado de {stage}.")


def fake_identity(server, password):
    return server.casefold() == DEMO_SERVER.casefold() and password == DEMO_PASSWORD


def terminal_deals(start, end):
    fault("terminal")
    opening, closing = end - timedelta(days=2, hours=1), end - timedelta(days=2)
    return [
        TerminalDeal(int(moment.timestamp()), kind, entry, 1, "EURUSD", price, 0.1, profit, *([0] * 10))
        for moment, kind, entry, price, profit in (
            (opening, 0, 0, 1.077, 0), (closing, 1, 1, 1.082, 50),
        ) if start <= moment < end
    ]


@partial(sync_to_async, thread_sensitive=False)
def resource(remote_id, *, update=None):
    require_remote(remote_id)
    try:
        pk = UUID(hex=remote_id.removeprefix(SIMULATED_REMOTE_PREFIX))
    except ValueError:
        raise NotFoundException("Referencia simulada inexistente.") from None
    if remote_id != SIMULATED_REMOTE_PREFIX + pk.hex:
        raise NotFoundException("Referencia simulada inexistente.")
    with closing(connection), transaction.atomic():
        action = Mt5Action.objects.select_for_update().select_related("user").filter(pk=pk).first()
        if (action is None or not service_user_allowed(action.user) or not action.simulated_resource
                or action.simulated_resource["removed"]):
            raise NotFoundException("Recurso simulado inexistente.")
        if update is not None:
            action.simulated_resource.update(update)
            action.save(update_fields=["simulated_resource"])
        return action


class SimulatedMetaApi:
    def __init__(self):
        self.metatrader_account_api = self
        self.provisioning_profile_api = self

    async def get_provisioning_profiles_with_infinite_scroll_pagination(self, filter=None):
        return []

    @partial(sync_to_async, thread_sensitive=False)
    def create_account(self, *, account):
        fault("provision")
        tag, = account["tags"]
        pk = UUID(hex=tag.removeprefix("fortuna-"))
        with closing(connection), transaction.atomic():
            action = Mt5Action.objects.select_for_update().select_related("user").get(pk=pk)
            if (action.finished_at is not None or not service_user_allowed(action.user)
                    or action.kind not in {Mt5Action.Kind.CREATE, Mt5Action.Kind.RECONNECT}
                    or action.login != account["login"] or action.server != account["server"]
                    or not fake_identity(account["server"], account["password"])):
                raise ValueError("Solicitud de aprovisionamiento simulado inválida.")
            if not action.simulated_resource:
                action.simulated_resource = {"name": account["name"], "removed": False, "subscriber": None}
                action.save(update_fields=["simulated_resource"])
        return SimulatedAccount(action)

    async def get_accounts_with_infinite_scroll_pagination(self, *, accounts_filter=None):
        return [SimpleNamespace(id=PROVIDER_ID)] if accounts_filter == {"copyFactoryRoles": ["PROVIDER"]} else []

    async def get_account(self, remote_id):
        return SimulatedAccount(await resource(remote_id))

    def close(self):
        pass


class SimulatedAccount:
    state = "DEPLOYED"
    copy_factory_roles = ("SUBSCRIBER",)

    def __init__(self, action):
        self.id = SIMULATED_REMOTE_PREFIX + action.pk.hex
        self.login = action.login
        self.server = action.server
        self.name = action.simulated_resource["name"]
        self.tags = [f"fortuna-{action.pk.hex}"]
        self.account_regions = {"local": self.id}

    async def wait_connected(self, **kwargs):
        fault("connection")

    async def remove(self):
        fault("remove")
        await resource(self.id, update={"removed": True, "subscriber": None})

    async def wait_removed(self, **kwargs):
        pass

    def get_rpc_connection(self):
        return SimulatedRpc()


class SimulatedRpc:
    def __init__(self):
        self._websocket_client = self

    async def connect(self):
        fault("connection")

    async def wait_synchronized(self, options):
        fault("connection")

    async def get_account_information(self):
        return {"balance": settings.SANDBOX_BALANCE}

    async def close(self):
        pass

    async def rpc_request(self, remote_id, request):
        fault("history")
        action = await resource(remote_id)
        request["accountId"] = remote_id
        if request["type"] != "getDealsByTimeRange":
            raise ValueError("Consulta RPC simulada no soportada.")
        start, end = (datetime.fromisoformat(request[key]) for key in ("startTime", "endTime"))
        position = f"{action.login}-{start:%Y%m%d}"
        deals = [
            {
                "id": position + str(index), "positionId": position, "time": moment,
                "type": kind, "entryType": entry, "symbol": "EURUSD", "volume": 0.1,
                "price": price, "commission": -1, "profit": profit, "swap": 0,
            }
            for index, (hours, kind, entry, price, profit) in enumerate((
                (1, "DEAL_TYPE_BUY", "DEAL_ENTRY_IN", 1.077, 0),
                (2, "DEAL_TYPE_SELL", "DEAL_ENTRY_OUT", 1.082, 50),
            ))
            if (moment := start + timedelta(hours=hours)) < end
        ]
        offset = request["offset"]
        return {"accountId": remote_id, "synchronizing": False, "deals": deals[offset:offset + request["limit"]]}


class SimulatedCopyFactory:
    async def get_strategies_with_infinite_scroll_pagination(self, options=None):
        return [{"accountId": PROVIDER_ID, "_id": STRATEGY_ID}]

    async def update_subscriber(self, remote_id, subscriber):
        fault("copy")
        await resource(remote_id, update={"subscriber": {"_id": remote_id, **subscriber}})

    async def get_subscriber(self, remote_id):
        action = await resource(remote_id)
        return action.simulated_resource["subscriber"]
