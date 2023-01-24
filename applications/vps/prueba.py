import asyncio
from metaapi_cloud_sdk import MetaApi, CopyFactory
from metaapi_cloud_sdk.clients.metaApi.tradeException import TradeException
from metaapi_cloud_sdk.clients.timeoutException import TimeoutException

app_token = "REDACTED_HISTORICAL_CREDENTIAL"

async def prueba_perfile():
    api = MetaApi(app_token)

    try:
        profiles = await api.provisioning_profile_api.get_provisioning_profiles()
        print(profiles[0].id)
    except Exception as err:
        print("Error en prueba_profile() el error es: ", err)

asyncio.run(prueba_perfile())