"""Read-only history of the explicitly configured MetaApi provider account."""
from asyncio import run, timeout
from hashlib import sha256
import logging
from types import SimpleNamespace
from uuid import UUID

from django.conf import settings
from django.core.cache import cache

from scripts_de_fortuna303.funtions_panel_user import build_batch
from .metaapi import metaapi_client, verify_remote_account
from .service_environment import require_remote, trading_backend


logger = logging.getLogger(__name__)


async def read_mother_history(account_id, start, end):
    if trading_backend() != "live":
        raise ValueError("El historial remoto solo está habilitado en producción.")
    require_remote(account_id)
    api = metaapi_client()
    try:
        async with timeout(15):
            remote = await api.metatrader_account_api.get_account(account_id)
            verify_remote_account(remote, account_id)
            if remote.state != "DEPLOYED" or remote.connection_status != "CONNECTED" or "PROVIDER" not in (remote.copy_factory_roles or []):
                raise ValueError("La cuenta madre debe ser un proveedor conectado y autorizado.")
            rpc = remote.get_rpc_connection()
            try:
                await rpc.connect()
                await rpc.wait_synchronized({"timeoutInSeconds": 8})
                # The validated history helper builds unsaved operation objects; no user records are written.
                operations, _, _, _ = await build_batch(rpc, SimpleNamespace(pk=None), start, end, remote=remote)
            finally:
                await rpc.close()
            return [
                {"open_time": op.open_time, "open_price": round(op.open_price, 5), "symbol": op.symbol,
                 "type": op.type, "volume": float(op.volume), "time": op.close_time,
                 "close_price": round(float(op.close_price), 5), "profit": float(op.profit)}
                for op in sorted(operations, key=lambda item: item.close_time, reverse=True)
            ]
    finally:
        api.close()


def mother_history(start, end):
    if trading_backend() != "live":
        return None
    account_id = settings.FORTUNA_SECRETS.get("METAAPI_MOTHER_ACCOUNT_ID")
    try:
        if not isinstance(account_id, str) or str(UUID(account_id)) != account_id:
            return None
    except ValueError:
        return None
    # Only the approved provider's display data is cached. Never cache credentials or errors.
    key = "fortuna-mother-history:" + sha256(account_id.encode()).hexdigest()
    previous = cache.get(key)
    if previous is not None:
        return previous
    end = end.replace(microsecond=end.microsecond // 1000 * 1000)
    start = start.replace(microsecond=start.microsecond // 1000 * 1000)
    try:
        history = run(read_mother_history(account_id, start, end))
    except Exception:
        logger.warning("No se pudo consultar el historial autorizado de la cuenta madre en MetaApi.")
        return None
    cache.set(key, history, 60)
    return history
