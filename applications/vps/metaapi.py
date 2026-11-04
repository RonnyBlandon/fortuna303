from asyncio import run
import logging
from cryptography.fernet import InvalidToken
from django.core.exceptions import PermissionDenied
from django.views.decorators.debug import sensitive_variables
from fortuna_303.settings.secrets import get_secret
from metaapi_cloud_sdk import MetaApi, CopyFactory
from metaapi_cloud_sdk.clients.error_handler import NotFoundException
from metaapi_cloud_sdk.clients.timeout_exception import TimeoutException
from django.contrib import messages
# import models
from .models import ARCHIVED, AccountMt5

# imports functions
from .functions import decrypt_password

app_token = get_secret("METAAPI_TOKEN")
logger = logging.getLogger(__name__)


@sensitive_variables("password")
async def create_server_mt5(name: str, login: str, password: str, server: str, level, request):
    # Mayormente los nombres de los servidores inician con el nombre del broker seguido de un "-" para 
    # difereciar los servidores de cuentas reales(Live) con las cuentas demo(Demo).
    # Para saber que cuenta de mt5 esta en la lista de brokers con perfiles de aprovisionamiento en metaapi
    # hay que tomar el nombre del broker antes del signo "-" y buscarlo en la lista de metaapi. 
    substrings = server.split("-")
    broker_name = substrings[0]
    
    try:
        api = MetaApi(app_token)
        account = None
        profile = None
        profiles = await api.provisioning_profile_api.get_provisioning_profiles()
        
        for item in profiles:
            if item.name == broker_name:
                profile = item
                break
        
        if not profile:
            # Hacemos la creación de la cuenta mt5 dejando que metaapi lo cree y configure en automático.
            account = await api.metatrader_account_api.create_account(account={
                'name': name,
                'type': 'cloud',
                'login': login,
                'platform': 'mt5',
                'region': 'new-york',
                # password can be investor password for read-only access
                'password': password,
                'server': server,
                'application': 'MetaApi',
                'copyFactoryRoles': ['SUBSCRIBER'],
                'magic': 0,
                'quoteStreamingIntervalInSeconds': 2.5,  # set to 0 to receive quote per tick
                # set this field to 'high' value if you want to increase uptime of your account (recommended for production environments)
                'reliability': 'high'
            })
        else:
            # Hacemos la creación de la cuenta mt5 con el perfile de aprovisionamiento.
            account = await api.metatrader_account_api.create_account(account={
                'name': name,
                'type': 'cloud',
                'login': login,
                'platform': 'mt5',
                'region': 'new-york',
                # password can be investor password for read-only access
                'password': password,
                'server': server,
                'provisioningProfileId': profile.id,
                'application': 'MetaApi',
                'copyFactoryRoles': ['SUBSCRIBER'],
                'magic': 0,
                'quoteStreamingIntervalInSeconds': 2.5,  # set to 0 to receive quote per tick
                # set this field to 'high' value if you want to increase uptime of your account (recommended for production environments)
                'reliability': 'high'
            })

        # Despues de crear la cuenta se verifica si la cuenta esta entre los limites del nivel de usuario
        if account:
            connection = account.get_rpc_connection()
            await connection.connect()
            await connection.wait_synchronized()

            account_info = await connection.get_account_information()
            balance = account_info['balance']

            if balance < level.min_balance or balance > level.max_balance:
                await account.remove()
                messages.add_message(request=request, level=messages.ERROR, message=f'Fallo en la creación y conexión de la cuenta. El balance de la cuenta debe estar entre {level.min_balance} y {level.max_balance} dólares.')
            else:
                return {'id': account.id}

        else:
            messages.add_message(request=request, level=messages.ERROR, message='Fallo en la creación y conexión de la cuenta. Los datos de la cuenta son incorrectos.')

    except TimeoutException:
        messages.add_message(request=request, level=messages.ERROR, message='Tiempo de espera excedido no se recibio ninguna respuesta, intentelo mas tarde o mande un mensaje en la pagina de contacto.')
    except Exception:
        logger.warning("Falló el aprovisionamiento de una cuenta MT5.")
        messages.error(request, "No se pudo conectar la cuenta MT5.")


async def configure_copyfactory(slave_account_id):
    try:
        api = MetaApi(app_token)
        copy_factory = CopyFactory(app_token)
        provider_accounts = await api.metatrader_account_api.get_accounts(accounts_filter={'copyFactoryRoles': ['PROVIDER']})
        if provider_accounts:
            master_metaapi_account = provider_accounts[0]

        slave_metaapi_account = await api.metatrader_account_api.get_account(slave_account_id)
        if (slave_metaapi_account is None) or slave_metaapi_account.copy_factory_roles is None or 'SUBSCRIBER' not \
                in slave_metaapi_account.copy_factory_roles:
            raise Exception('Please specify SUBSCRIBER copyFactoryRoles value in your MetaApi '
                            'account in order to use it in CopyFactory API')

        configuration_api = copy_factory.configuration_api
        strategies = await configuration_api.get_strategies()
        strategy = next(
            (s for s in strategies if s['accountId'] == master_metaapi_account.id), None)
        if strategy:
            strategy_id = strategy['_id']
        else:
            strategy_id = await configuration_api.generate_strategy_id()
            strategy_id = strategy_id['id']

        # create subscriber
        suscriber = await configuration_api.update_subscriber(slave_metaapi_account.id, {
            'name': f'Esta suscripción es de {slave_metaapi_account.name}',
            'subscriptions': [
                {
                    'strategyId': strategy_id,
                    'multiplier': 1
                }
            ]
        })

        return suscriber

    except Exception:
        logger.warning("Falló la configuración de CopyFactory.")


async def delete_server_mt5(account_id):
    api = MetaApi(app_token)
    try:
        account = await api.metatrader_account_api.get_account(account_id=account_id)
        await account.remove()
    except NotFoundException:
        # A previous request or the suspension job may already have removed it.
        pass


@sensitive_variables("password")
def provision_mt5(user, login, password, server, request):
    account = run(create_server_mt5(
        user.get_full_name(), login, password, server, user.level, request,
    ))
    if not account:
        return None

    remote_id = account["id"]
    if AccountMt5.objects.filter(id_client_metaapi=remote_id).exists():
        logger.warning("MetaApi devolvió una referencia MT5 ya vinculada.")
        return None

    subscriber = run(configure_copyfactory(remote_id))
    if getattr(subscriber, "status_code", None) == 204:
        return remote_id

    try:
        run(delete_server_mt5(remote_id))
    except Exception:
        logger.warning("No se pudo retirar una cuenta MT5 tras fallar su configuración.")
    return None


@sensitive_variables("password")
def reconnect_mt5_account(account, user, request):
    if account.id_user_id != user.pk or user.pk != request.user.pk:
        raise PermissionDenied
    if account.status != "0" or not account.reconnect or not user.is_active or not user.subscriber:
        return False

    try:
        password = decrypt_password(account.password)
    except InvalidToken:
        logger.warning("Se rechazó una credencial MT5 inválida.")
        return False

    remote_id = provision_mt5(user, account.login, password, account.server, request)
    if not remote_id:
        return False

    account.status = "1"
    account.id_client_metaapi = remote_id
    account.reconnect = False
    account.save(update_fields=["status", "id_client_metaapi", "reconnect"])
    user.due_payments = False
    user.save(update_fields=["due_payments"])
    return True


def archive_mt5_account(account, user):
    if account.id_user_id != user.pk or not user.is_active:
        raise PermissionDenied
    if account.status == ARCHIVED:
        return True

    remote_id = account.id_client_metaapi
    if remote_id:
        if AccountMt5.objects.filter(id_client_metaapi=remote_id).exclude(pk=account.pk).exists():
            logger.warning("Se rechazó el retiro de una referencia MT5 compartida.")
            return False
        try:
            run(delete_server_mt5(remote_id))
        except Exception:
            logger.warning("No se pudo confirmar el retiro de la cuenta MT5.")
            return False

    account.status = ARCHIVED
    account.reconnect = False
    account.save(update_fields=["status", "reconnect"])
    return True
