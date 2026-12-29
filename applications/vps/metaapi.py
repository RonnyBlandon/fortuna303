from asyncio import run, timeout
from datetime import UTC
import logging

from cryptography.fernet import InvalidToken
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from metaapi_cloud_sdk import CopyFactory, MetaApi
from metaapi_cloud_sdk.clients.error_handler import NotFoundException

from applications.payments.products import operational_subscription, outstanding_mt5
from applications.users.models import User
from fortuna_303.business_time import business_now
from fortuna_303.settings.secrets import get_secret

from .functions import decrypt_password
from .models import ARCHIVED, AccountMt5, Mt5Action
from .service_environment import account_remote_allowed, remote_allowed, require_remote, service_user_allowed, trading_backend
from .simulated_trading import SimulatedCopyFactory, SimulatedMetaApi, fake_identity


logger = logging.getLogger(__name__)
REMOVALS = {Mt5Action.Kind.ARCHIVE, Mt5Action.Kind.VPS, Mt5Action.Kind.TRADER}


def metaapi_client():
    mode = trading_backend()
    if mode == "simulated":
        return SimulatedMetaApi()
    if mode == "live":
        return MetaApi(get_secret("METAAPI_TOKEN"), {"retryOpts": {"retries": 0}})
    raise PermissionDenied("MetaApi está deshabilitado en este entorno.")


def verify_remote_account(account, remote_id, login=None, server=None):
    if (account.id != remote_id
            or (login is not None and str(account.login).lstrip("0") != login.lstrip("0"))
            or (server is not None and account.server.casefold() != server.casefold())):
        raise ValueError("La identidad remota de MT5 no coincide.")


@sensitive_variables("password", "payload")
async def create_server_mt5(name, login, password, server, level, request, *, tag):
    api = metaapi_client()
    try:
        async with timeout(180):
            profiles = await api.provisioning_profile_api.get_provisioning_profiles_with_infinite_scroll_pagination({})
            profile = next((item for item in profiles if item.name == server.split("-")[0]), None)
            payload = {
                "name": name, "type": "cloud", "login": login, "platform": "mt5", "region": "new-york",
                "password": password, "server": server, "application": "MetaApi", "tags": [tag],
                "copyFactoryRoles": ["SUBSCRIBER"], "magic": 0, "quoteStreamingIntervalInSeconds": 2.5,
                "reliability": "high",
            }
            if profile:
                payload["provisioningProfileId"] = profile.id
            account = await api.metatrader_account_api.create_account(account=payload)
            verify_remote_account(account, account.id, login, server)
            if tag not in (account.tags or []):
                raise ValueError("La cuenta aprovisionada no confirma la solicitud.")
            await account.wait_connected(timeout_in_seconds=60)
            rpc = account.get_rpc_connection()
            try:
                await rpc.connect()
                await rpc.wait_synchronized({"timeoutInSeconds": 60})
                balance = (await rpc.get_account_information())["balance"]
            finally:
                await rpc.close()
            if not level.min_balance <= balance <= level.max_balance:
                messages.error(request, f"El balance debe estar entre {level.min_balance} y {level.max_balance} dólares.")
                # El resultado remoto existe. Requiere revisión antes de un nuevo aprovisionamiento.
                return {"id": account.id, "eligible": False}
            return {"id": account.id}
    finally:
        api.close()


async def configure_copyfactory(slave_account_id):
    require_remote(slave_account_id)
    api = metaapi_client()
    try:
        async with timeout(90):
            configuration = (
                SimulatedCopyFactory() if trading_backend() == "simulated"
                else CopyFactory(get_secret("METAAPI_TOKEN")).configuration_api
            )
            providers = await api.metatrader_account_api.get_accounts_with_infinite_scroll_pagination(
                accounts_filter={"copyFactoryRoles": ["PROVIDER"]},
            )
            slave = await api.metatrader_account_api.get_account(slave_account_id)
            verify_remote_account(slave, slave_account_id)
            if not providers or "SUBSCRIBER" not in (slave.copy_factory_roles or []):
                raise ValueError("Faltan roles de CopyFactory.")
            strategies = await configuration.get_strategies_with_infinite_scroll_pagination()
            strategy = next((item for item in strategies if item["accountId"] == providers[0].id), None)
            if strategy is None:
                raise ValueError("El proveedor CopyFactory requiere una estrategia configurada.")
            strategy_id = strategy["_id"]
            await configuration.update_subscriber(slave_account_id, {
                "name": f"Esta suscripción es de {slave.name}",
                "subscriptions": [{"strategyId": strategy_id, "multiplier": 1}],
            })
            subscriber = await configuration.get_subscriber(slave_account_id)
            if (subscriber["_id"] != slave_account_id
                    or [(item["strategyId"], item["multiplier"]) for item in subscriber["subscriptions"]]
                    != [(strategy_id, 1)]):
                raise ValueError("CopyFactory no confirmó la suscripción solicitada.")
            return True
    finally:
        api.close()


async def delete_server_mt5(account_id, *, login, server):
    require_remote(account_id)
    api = metaapi_client()
    try:
        async with timeout(90):
            try:
                account = await api.metatrader_account_api.get_account(account_id)
                verify_remote_account(account, account_id, login, server)
                await account.remove()
                await account.wait_removed(timeout_in_seconds=45)
            except NotFoundException:
                pass
    finally:
        api.close()


async def remote_account_absent(account_id):
    require_remote(account_id)
    api = metaapi_client()
    try:
        async with timeout(30):
            try:
                account = await api.metatrader_account_api.get_account(account_id)
                verify_remote_account(account, account_id)
            except NotFoundException:
                return True
            return False
    finally:
        api.close()


def pending_actions(user):
    return Mt5Action.objects.filter(user=user, finished_at__isnull=True)


def reserve_action(user, kind, *, account=None, login=None, server=None):
    # El llamador tiene bloqueado al usuario y, cuando corresponde, su cuenta.
    if pending_actions(user).exists():
        return None
    return Mt5Action.objects.create(
        user=user, account=account, kind=kind,
        login=account.login if account else login, server=account.server if account else server,
        previous_status=account.status if account else "",
        previous_remote_id=account.id_client_metaapi if account else "",
    )


def same_account(action, account):
    return (
        account is not None and account.pk == action.account_id and account.id_user_id == action.user_id
        and account.status == action.previous_status and account.id_client_metaapi == action.previous_remote_id
        and account.login == action.login and account.server == action.server
    )


def finish_action(action):
    action.finished_at = (
        business_now().astimezone(UTC).replace(tzinfo=None)
        if trading_backend() == "simulated" else timezone.now()
    )
    action.save(update_fields=["finished_at"])


def unique_remote_reference(remote_id, account_id):
    return remote_allowed(remote_id) and not AccountMt5.objects.filter(
        id_client_metaapi=remote_id,
    ).exclude(pk=account_id).exists()


def lock_reference(namespace, value):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"fortuna303.mt5.{namespace}:{value}"],
        )


def report_pending(action):
    logger.warning("Acción MT5 pendiente de conciliación. Acción local %s (%s).", action.pk, action.kind)


@sensitive_variables("password")
def provision_mt5(user, login, password, server, request, *, account=None):
    if user.pk != request.user.pk:
        raise PermissionDenied
    kind = Mt5Action.Kind.RECONNECT if account else Mt5Action.Kind.CREATE
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        if not service_user_allowed(user) or not operational_subscription(user):
            return False
        if account:
            account = AccountMt5.objects.select_for_update().get(pk=account.pk, id_user=user)
            if (account.status != "0" or not account.reconnect or outstanding_mt5(user)
                    or not account_remote_allowed(account)
                    or not unique_remote_reference(account.id_client_metaapi, account.pk)):
                return False
            login, server = account.login, account.server
            try:
                password = decrypt_password(account.password)
            except InvalidToken:
                logger.warning("Se rechazó una credencial MT5 inválida.")
                return False
        elif user.due_payments or AccountMt5.objects.get_account_mt5(user.pk).exists():
            return False
        simulated = trading_backend() == "simulated"
        if simulated and not fake_identity(server, password):
            return False
        normalized_login = login.lstrip("0")
        lock_reference("login", normalized_login)
        login_claim = {"login__regex": f"^0*{normalized_login}$", "server__iexact": server}
        pending = pending_actions(user).first()
        if (not normalized_login.isascii() or not normalized_login.isdecimal()
                or AccountMt5.objects.filter(**login_claim).exclude(status=ARCHIVED).exclude(
                    pk=account.pk if account else None,
                ).exists()
                or Mt5Action.objects.filter(**login_claim, finished_at__isnull=True).exclude(
                    pk=pending.pk if pending else None,
                ).exists()):
            return False
        if pending and simulated and pending.kind == kind and pending.login == login and pending.server == server and (
            same_account(pending, account) if account else pending.account_id is None
        ):
            action = pending
        else:
            action = reserve_action(user, kind, account=account, login=login, server=server)
        if action is None:
            return False

    try:
        result = run(create_server_mt5(
            user.get_full_name(), login, password, server, user.level, request, tag=f"fortuna-{action.pk.hex}",
        ))
        if not result or not unique_remote_reference(result["id"], None):
            report_pending(action)
            return False
        remote_id = result["id"]
        Mt5Action.objects.filter(pk=action.pk).update(remote_id=remote_id)
        if not result.get("eligible", True):
            report_pending(action)
            return False
        if not run(configure_copyfactory(remote_id)):
            report_pending(action)
            return False
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=user.pk)
            action = Mt5Action.objects.select_for_update().get(pk=action.pk)
            if action.finished_at or not service_user_allowed(user) or not operational_subscription(user):
                report_pending(action)
                return False
            lock_reference("remote", remote_id)
            if not unique_remote_reference(remote_id, None):
                report_pending(action)
                return False
            if account:
                account = AccountMt5.objects.select_for_update().get(pk=account.pk)
                if not same_account(action, account) or not account.reconnect or outstanding_mt5(user):
                    report_pending(action)
                    return False
                account.status = "1"
                account.reconnect = False
                account.id_client_metaapi = remote_id
                account.save(update_fields=["status", "reconnect", "id_client_metaapi"])
                user.due_payments = False
                user.save(update_fields=["due_payments"])
            else:
                if user.due_payments or AccountMt5.objects.get_account_mt5(user.pk).exists():
                    report_pending(action)
                    return False
                AccountMt5.objects.create_account_mt5(login, password, server, remote_id, "1", False, user)
            finish_action(action)
        return True
    except Exception:
        report_pending(action)
        return False


def reconnect_mt5_account(account, user, request):
    if account.id_user_id != user.pk or user.pk != request.user.pk:
        raise PermissionDenied
    return provision_mt5(user, account.login, None, account.server, request, account=account)


def confirm_removal(action, *, new):
    if action.kind not in REMOVALS:
        raise ValueError("La acción no corresponde a un retiro.")
    if not service_user_allowed(action.user):
        return False
    remote_id = action.previous_remote_id
    if not remote_id:
        return action.kind == Mt5Action.Kind.ARCHIVE
    if action.account is None or not account_remote_allowed(action.account):
        return False
    if not unique_remote_reference(remote_id, action.account_id):
        return False
    try:
        if new or trading_backend() == "simulated":
            run(delete_server_mt5(remote_id, login=action.login, server=action.server))
            return True
        if run(remote_account_absent(remote_id)):
            return True
    except Exception:
        pass
    report_pending(action)
    return False


def archive_mt5_account(account, user, *, check=None):
    if account.id_user_id != user.pk or not user.is_active:
        raise PermissionDenied
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        account = AccountMt5.objects.select_for_update().get(pk=account.pk, id_user=user)
        if (not service_user_allowed(user) or not user.subscriber
                or (trading_backend() == "simulated" and not account_remote_allowed(account))
                or (check and not check(user))):
            return False
        if account.status == ARCHIVED:
            return True
        action = pending_actions(user).first()
        new = action is None
        if new:
            if account.id_client_metaapi and not unique_remote_reference(account.id_client_metaapi, account.pk):
                return False
            action = reserve_action(user, Mt5Action.Kind.ARCHIVE, account=account)
        elif action.kind != Mt5Action.Kind.ARCHIVE or not same_account(action, account):
            return False

    if not confirm_removal(action, new=new):
        return False
    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)
        action = Mt5Action.objects.select_for_update().get(pk=action.pk)
        account = AccountMt5.objects.select_for_update().get(pk=account.pk)
        if action.finished_at:
            return account.status == ARCHIVED
        if not same_account(action, account):
            report_pending(action)
            return False
        account.status = ARCHIVED
        account.reconnect = False
        account.save(update_fields=["status", "reconnect"])
        finish_action(action)
    return True
