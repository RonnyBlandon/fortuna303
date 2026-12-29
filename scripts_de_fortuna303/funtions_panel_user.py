from asyncio import run, timeout
from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import logging
from math import isfinite

from django.db import transaction
from metaapi_cloud_sdk.metaapi.models import format_date

from applications.payments.models import TraderPayment
from applications.users.models import User
from applications.vps.metaapi import metaapi_client, unique_remote_reference, verify_remote_account
from applications.vps.models import AccountManagement, AccountMt5, AccountOperation, Mt5Action
from applications.vps.service_environment import account_remote_allowed, require_remote, service_user_allowed, trading_backend
from fortuna_303.business_time import LOCAL_ZONE, business_now
from applications.payments.products import operational_subscription


logger = logging.getLogger(__name__)
PAGE_SIZE = 1000
TRADE_TYPES = {"DEAL_TYPE_BUY": "Venta", "DEAL_TYPE_SELL": "Compra"}
OTHER_DEAL_TYPES = {
    "DEAL_TYPE_BALANCE", "DEAL_TYPE_CREDIT", "DEAL_TYPE_CHARGE", "DEAL_TYPE_CORRECTION",
    "DEAL_TYPE_BONUS", "DEAL_TYPE_COMMISSION", "DEAL_TYPE_COMMISSION_DAILY",
    "DEAL_TYPE_COMMISSION_MONTHLY", "DEAL_TYPE_COMMISSION_AGENT_DAILY",
    "DEAL_TYPE_COMMISSION_AGENT_MONTHLY", "DEAL_TYPE_INTEREST", "DEAL_TYPE_BUY_CANCELED",
    "DEAL_TYPE_SELL_CANCELED", "DEAL_DIVIDEND", "DEAL_DIVIDEND_FRANKED", "DEAL_TAX",
}
OPEN = "DEAL_ENTRY_IN"
CLOSE = "DEAL_ENTRY_OUT"
JPY = {"USDJPY", "EURJPY", "GBPJPY", "AUDJPY", "CADJPY", "CHFJPY", "NZDJPY"}
USD = {"AUDUSD", "EURUSD", "GBPUSD", "NZDUSD"}
OTHER = {
    "AUDCAD", "AUDCHF", "AUDNZD", "CADCHF", "EURGBP", "EURAUD", "EURCAD", "EURCHF",
    "EURNZD", "GBPAUD", "GPBCAD", "GPBCHF", "GBPNZD", "NZDCAD", "NZDCHF", "USDCAD", "USDCHF",
}


def trading_week(now):
    local = now.astimezone(LOCAL_ZONE)
    sunday = local.date() - timedelta(days=(local.weekday() + 1) % 7)
    start = datetime.combine(sunday, time(19), LOCAL_ZONE)
    if local < start:
        start -= timedelta(days=7)
    return start


def timestamp(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Fecha de operación inválida.")
    return value


def number(value):
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        raise ValueError("Importe de operación inválido.")
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("Importe de operación inválido.")
    return amount


def identifier(value):
    if not isinstance(value, str) or not value or len(value) > 50:
        raise ValueError("Identificador de operación inválido.")
    return value


def complete_deals(response, remote_id):
    if (not remote_id or not isinstance(response, dict) or response.get("synchronizing") is not False
            or response.get("accountId") != remote_id
            or not isinstance(response.get("deals"), list)):
        raise ValueError("MetaApi devolvió un historial incompleto o de otra cuenta.")
    return response["deals"]


async def request_deals(rpc, remote, request_type, **parameters):
    # SDK 29.1.1: los métodos get_deals_* descartan accountId. rpc_request
    # conserva el sobre y escribe en la solicitud el ID de la instancia a la que la envió.
    request = {"application": "RPC", "type": request_type, **parameters}
    response = await rpc._websocket_client.rpc_request(remote.id, request)
    routed_id = request.get("accountId")
    if routed_id not in remote.account_regions.values():
        raise ValueError("La instancia RPC no pertenece a la cuenta MetaApi verificada.")
    return complete_deals(response, routed_id)


def deal_identity(deal):
    return identifier(deal["id"])


def local_time(value):
    return value.astimezone(LOCAL_ZONE).replace(tzinfo=None, microsecond=0)


def partial_close_price(symbol, direction, opening, volume, profit, closing):
    # Misma aproximación histórica por pips para los símbolos configurados.
    if symbol in JPY:
        distance = abs(profit / (volume / opening * 1000) / 100)
        places = 4
    elif symbol in OTHER:
        distance = abs(profit / (volume / opening * 10) / 10000)
        places = 6
    elif symbol in USD:
        distance = abs(profit / (10 * volume) / 10000)
        places = 6
    else:
        return closing
    return round(opening + distance if (direction == "Compra") == (profit > 0) else opening - distance, places)


def parse_trade(deal):
    position = identifier(deal["positionId"])
    moment = timestamp(deal["time"])
    direction = deal["type"]
    entry = deal["entryType"]
    symbol = deal["symbol"]
    price, volume, profit = (number(deal[key]) for key in ("price", "volume", "profit"))
    commission, swap = (number(deal.get(key, 0)) for key in ("commission", "swap"))
    if (direction not in TRADE_TYPES or entry not in {OPEN, CLOSE}
            or not isinstance(symbol, str) or not symbol or len(symbol) > 10 or price <= 0 or volume <= 0):
        raise ValueError("Operación sin una apertura o cierre compatible.")
    return position, moment, direction, entry, symbol, price, volume, commission, swap, profit


async def build_batch(rpc, account, start, end, *, remote):
    balance = number((await rpc.get_account_information())["balance"])
    seen = set()
    openings = defaultdict(list)
    closures = defaultdict(list)
    balance_change = Decimal(0)
    for offset in range(0, 100_000, PAGE_SIZE):
        page = await request_deals(
            rpc, remote, "getDealsByTimeRange", startTime=format_date(start), endTime=format_date(end),
            offset=offset, limit=PAGE_SIZE,
        )
        if len(page) > PAGE_SIZE:
            raise ValueError("Paginación de historial inválida.")
        for deal in page:
            deal_id = deal_identity(deal)
            moment = timestamp(deal["time"])
            if deal_id in seen or not start <= moment < end:
                raise ValueError("Historial duplicado o fuera de período.")
            seen.add(deal_id)
            kind = deal["type"]
            if kind not in TRADE_TYPES and kind not in OTHER_DEAL_TYPES:
                raise ValueError("Tipo de operación inválido.")
            profit = number(deal["profit"])
            if kind == "DEAL_TYPE_BALANCE":
                balance_change += profit
            if kind in TRADE_TYPES:
                trade = parse_trade(deal)
                destination = openings if trade[3] == OPEN else closures
                destination[trade[0]].append(trade)
        if len(page) < PAGE_SIZE:
            break
    else:
        raise ValueError("Se alcanzó el límite de páginas de historial.")

    operations = []
    for position, exits in closures.items():
        entries = openings[position]
        first_closure_in_week = True
        if not entries:
            earlier = await request_deals(rpc, remote, "getDealsByPosition", positionId=position)
            prior_ids = set()
            returned_closes = set()
            for deal in earlier:
                deal_id = deal_identity(deal)
                trade = parse_trade(deal)
                if trade[0] != position or deal_id in prior_ids:
                    raise ValueError("Historial de posición inconsistente.")
                prior_ids.add(deal_id)
                if trade[3] == OPEN and trade[1] < start:
                    entries.append(trade)
                if trade[3] == CLOSE:
                    if trade[1] < start:
                        first_closure_in_week = False
                    elif trade[1] < end:
                        returned_closes.add(trade)
            if returned_closes != set(exits):
                raise ValueError("La consulta por posición no coincide con el lote semanal.")
        entries.sort(key=lambda trade: trade[1])
        exits.sort(key=lambda trade: trade[1])
        if not entries:
            raise ValueError("Falta la apertura de una posición cerrada.")
        first, last = exits[0], exits[-1]
        opening = entries[-1]
        direction = TRADE_TYPES[last[2]]
        if (opening[1] > first[1] or not isfinite(float(opening[5]))
                or any(t[4] != last[4] or t[2] != last[2] for t in exits)
                or any(t[4] != last[4] or t[2] == last[2] for t in entries)):
            raise ValueError("Aperturas y cierres incompatibles.")
        volume = sum(trade[6] for trade in exits)
        if volume > sum(trade[6] for trade in entries):
            raise ValueError("El volumen cerrado supera las aperturas recibidas.")
        commission = sum(trade[7] for trade in exits)
        if first_closure_in_week:
            commission += sum(trade[7] for trade in entries)
        profit = sum(trade[9] for trade in exits)
        close_price = last[5]
        if len(exits) > 1:
            close_price = partial_close_price(last[4], direction, opening[5], volume, profit, close_price)
        operations.append(AccountOperation(
            id_account_mt5_id=account.pk, history_week=start.date(), position_id=position,
            open_time=local_time(opening[1]), open_price=float(opening[5]), symbol=last[4], type=direction,
            volume=round(volume, 2), close_time=local_time(last[1]), close_price=str(close_price),
            commission=round(commission, 2), swap=round(sum(trade[8] for trade in exits), 2),
            profit=round(profit, 2),
        ))
    return operations, sorted(seen), balance, balance_change


async def list_orders_deals(account, start, end):
    require_remote(account.id_client_metaapi)
    api = metaapi_client()
    try:
        async with timeout(180):
            remote = await api.metatrader_account_api.get_account(account.id_client_metaapi)
            verify_remote_account(remote, account.id_client_metaapi, account.login, account.server)
            if remote.state not in {"DEPLOYING", "DEPLOYED"}:
                raise ValueError("La cuenta remota requiere revisión de su despliegue.")
            await remote.wait_connected(timeout_in_seconds=60)
            rpc = remote.get_rpc_connection()
            try:
                await rpc.connect()
                await rpc.wait_synchronized({"timeoutInSeconds": 60})
                return await build_batch(rpc, account, start, end, remote=remote)
            finally:
                await rpc.close()
    finally:
        api.close()


def validate_fields(instance, names):
    for name in names:
        field = instance._meta.get_field(name)
        field.clean(getattr(instance, field.attname), instance)


OPERATION_FIELDS = (
    "open_time", "open_price", "symbol", "type", "volume", "close_time", "close_price",
    "commission", "swap", "profit",
)


@transaction.atomic
def operations_database(snapshot, start, end, batch):
    if trading_week(end) != start:
        raise ValueError("El punto de sincronización no pertenece a la semana solicitada.")
    operations, deal_ids, balance, balance_change = batch
    user = User.objects.select_for_update().get(pk=snapshot.id_user_id)
    accounts = list(AccountMt5.objects.select_for_update().filter(id_user=user, status="1"))
    if (not service_user_allowed(user) or not operational_subscription(user) or len(accounts) != 1
            or Mt5Action.objects.filter(user=user, finished_at__isnull=True).exists()):
        return False
    account = accounts[0]
    if (account.pk != snapshot.pk or account.id_client_metaapi != snapshot.id_client_metaapi
            or account.login != snapshot.login or account.server != snapshot.server
            or not account_remote_allowed(account)
            or AccountMt5.objects.filter(id_client_metaapi=account.id_client_metaapi).exclude(pk=account.pk).exists()):
        return False
    observed = end.astimezone(UTC).replace(tzinfo=None)
    if account.history_synced_at:
        if observed <= account.history_synced_at:
            return False
        previous = account.history_synced_at.replace(tzinfo=UTC)
        if trading_week(previous) == start and not set(account.history_deal_ids).issubset(deal_ids):
            raise ValueError("Faltan operaciones ya sincronizadas.")
    by_position = {}
    for operation in operations:
        if (operation.id_account_mt5_id != account.pk or operation.history_week != start.date()
                or operation.position_id in by_position
                or not local_time(start) <= operation.close_time <= local_time(end)):
            raise ValueError("Operación fuera de la cuenta o del período.")
        identifier(operation.position_id)
        validate_fields(operation, OPERATION_FIELDS)
        by_position[operation.position_id] = operation

    previous_rows = AccountOperation.objects.filter(id_account_mt5=account)
    if previous_rows.filter(history_week=start.date()).exclude(position_id__in=by_position).exists():
        raise ValueError("El lote omite posiciones previamente registradas.")
    legacy = list(previous_rows.filter(
        position_id__isnull=True, close_time__gte=local_time(start), close_time__lte=local_time(end),
    ))
    adopted = {}
    for row in legacy:
        matches = [trade for trade in operations if (
            row.open_time, row.open_price, row.symbol, row.type,
        ) == (trade.open_time, trade.open_price, trade.symbol, trade.type)]
        if len(matches) != 1 or matches[0].position_id in adopted:
            raise ValueError("Una operación histórica requiere conciliación antes de actualizar el período.")
        adopted[matches[0].position_id] = row

    week_start = start.date()
    week_end = week_start + timedelta(days=5)
    summaries = AccountManagement.objects.filter(id_user=user, end_date=week_end)
    management = summaries.order_by("-pk").first()
    if management and summaries.exclude(pk=management.pk).exists():
        raise ValueError("Hay varias gestiones para el mismo período.")
    profit = sum((trade.profit for trade in operations), Decimal(0))
    commission = sum((trade.commission for trade in operations), Decimal(0))
    swap = sum((trade.swap for trade in operations), Decimal(0))
    net = profit - abs(commission) + swap
    if management is None:
        management = AccountManagement(
            id_user=user, start_date=week_start, end_date=week_end,
            start_balance=round(balance - net, 2), source_account=account,
        )
    elif not operations and any((management.gross_profit, management.commission, management.swap)):
        raise ValueError("La gestión previa indica operaciones ausentes del lote.")
    financial = {
        "withdraw_deposit": round(balance_change, 2), "end_balance": round(balance, 2),
        "gross_profit": profit, "commission": commission, "swap": swap, "net_profit": net,
    }
    billed = management.pk and TraderPayment.objects.filter(id_management=management).exists()
    other_account = management.source_account_id not in (None, account.pk)
    if management.pk and management.source_account_id is None:
        other_account = AccountOperation.objects.filter(
            id_account_mt5__id_user=user, close_time__gte=local_time(start), close_time__lte=local_time(end),
        ).exclude(id_account_mt5=account).exists()
    update_management = not billed and not other_account
    if update_management:
        management.source_account = account
        for field, value in financial.items():
            setattr(management, field, value)
        validate_fields(management, ("start_balance", *financial))
    elif other_account or any(getattr(management, field) != value for field, value in financial.items()):
        logger.warning("La gestión requiere revisar el historial actualizado. Gestión local %s.", management.pk)

    for position, row in adopted.items():
        row.history_week = week_start
        row.position_id = position
        row.save(update_fields=["history_week", "position_id"])
    for position, operation in by_position.items():
        AccountOperation.objects.update_or_create(
            id_account_mt5=account, history_week=week_start, position_id=position,
            defaults={name: getattr(operation, name) for name in OPERATION_FIELDS},
        )
    if update_management:
        management.save()
    account.history_synced_at = observed
    account.history_deal_ids = deal_ids
    account.save(update_fields=["history_synced_at", "history_deal_ids"])
    return True


def history_and_profit(*, buyer_id=None):
    failed = 0
    snapshots = AccountMt5.objects.filter(status="1", id_user__is_active=True, id_user__subscriber=True).select_related("id_user")
    if buyer_id is not None:
        snapshots = snapshots.filter(id_user_id=buyer_id)
    elif trading_backend() == "simulated":
        raise ValueError("Indica el comprador Sandbox para sincronizar.")
    for snapshot in snapshots.iterator(chunk_size=100):
        if not service_user_allowed(snapshot.id_user) or not operational_subscription(snapshot.id_user):
            continue
        if (not account_remote_allowed(snapshot) or not unique_remote_reference(snapshot.id_client_metaapi, snapshot.pk)
                or snapshots.filter(id_user_id=snapshot.id_user_id).exclude(pk=snapshot.pk).exists()
                or Mt5Action.objects.filter(user_id=snapshot.id_user_id, finished_at__isnull=True).exists()):
            failed += 1
            logger.error("Historial MT5 pendiente por vínculos ambiguos. Cuenta local %s.", snapshot.pk)
            continue
        end = business_now().astimezone(UTC)
        # El SDK envía endTime con precisión de milisegundos.
        end = end.replace(microsecond=end.microsecond // 1000 * 1000)
        start = trading_week(end)
        try:
            batch = run(list_orders_deals(snapshot, start, end))
            operations_database(snapshot, start, end, batch)
        except Exception:
            failed += 1
            logger.error("Falló la sincronización MT5. Cuenta local %s, semana %s.", snapshot.pk, start.date())
    return failed
