"""Funciones extras de python para la aplicacion payments."""
from base64 import urlsafe_b64encode
from datetime import timedelta
import re

from cryptography.fernet import Fernet, InvalidToken
from django.views.decorators.debug import sensitive_variables
from django.utils.crypto import salted_hmac
import pandas as pd
# functions own
from fortuna_303.settings.secrets import get_secret
from fortuna_303.business_time import business_now

from .service_environment import trading_backend

""" Funciones con la api de Metatrader 5 """

def trading_history():
    mode = trading_backend()
    now = business_now()
    from_date = now - timedelta(weeks=4)
    to_date = now + timedelta(days=1)
    if mode == "simulated":
        from .simulated_trading import terminal_deals
        try:
            history_orders = terminal_deals(from_date, to_date)
        except ConnectionError:
            return None
    elif mode == "live":
        from .mother_history import mother_history
        return mother_history(from_date, now)
    else:
        return None
    return format_terminal_history(history_orders)


def format_terminal_history(history_orders):
    if history_orders is None:
        return None
    if not history_orders:
        return []
    else:
        # Metemos en dataframe los datos extraidos de la terminal y solo tomamos los datos necesarios
        df = pd.DataFrame(list(history_orders),
                          columns=history_orders[0]._asdict().keys())
        df.drop(['magic', 'commission', 'swap', 'external_id', 'order',
                'time_msc', 'ticket', 'reason', 'comment', 'fee'], axis=1, inplace=True)
        df['type'] = df['type'].astype('string')
        df.loc[df['type'] == '0', 'type'] = 'Venta'
        df.loc[df['type'] == '1', 'type'] = 'Compra'
        df['time'] = pd.to_datetime(df['time'], unit='s')
        list_data = df.to_dict('records')

        data = []  # Creamos una lista vacia para agregar los dict con los datos de la orden
        for register in list_data:
            if register['entry'] == 1:
                # usamos insert() para ordenar la lista de forma desendente
                data.insert(0, register)

        # Agregamos a las ordenes de salida datos extras de las ordenes de entrada
        for i in range(len(data)):
            for j in list_data:
                if j['entry'] == 0:
                    if data[i]['position_id'] == j['position_id']:
                        data[i]['open_time'] = j['time']
                        data[i]['open_price'] = j['price']

        # Reordenamos las claves de los dicts tomando solo las claves que se mostraran en el template
        ordered_data = []
        for i in range(len(data)):
            try:
                ordered_dicts = {}
                ordered_dicts['open_time'] = data[i]['open_time']
                ordered_dicts['open_price'] = round(data[i]['open_price'], 5)
                ordered_dicts['symbol'] = data[i]['symbol']
                ordered_dicts['type'] = data[i]['type']
                ordered_dicts['volume'] = data[i]['volume']
                ordered_dicts['time'] = data[i]['time']
                ordered_dicts['close_price'] = round(data[i]['price'], 5)
                ordered_dicts['profit'] = round(data[i]['profit'], 2)
            except Exception as err:
                print("Error al ordenar los ordered_dicts: ", err)

            ordered_data.append(ordered_dicts)

        return ordered_data


""" Funciones generales de vps """

def credential_cipher():
    if trading_backend() == "simulated":
        digest = salted_hmac("fortuna303.local.mt5", "simulated", algorithm="sha256").digest()
        return Fernet(urlsafe_b64encode(digest))
    return Fernet(get_secret("KEY_TO_ENCRYPT_AND_DECRYPT"))


# Funcion para encriptar los password de las cuentas mt5
@sensitive_variables("password", "key")
def encrypt_password(password):

    return credential_cipher().encrypt(password.encode())


# Funcion para desencriptar los password de las cuentas mt5
@sensitive_variables("password", "key", "token", "literal")
def decrypt_password(password: str | bytes):
    # CharField stored the bytes returned by Fernet as b'...'.
    if isinstance(password, bytes):
        try:
            password = password.decode("ascii")
        except UnicodeDecodeError:
            raise InvalidToken from None
    if not isinstance(password, str) or len(password) > 800:
        raise InvalidToken
    literal = re.fullmatch(r"""b(['"])([A-Za-z0-9_-]+={0,2})\1""", password)
    token = literal[2] if literal else password
    if not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", token):
        raise InvalidToken

    try:
        return credential_cipher().decrypt(token.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise InvalidToken from None


#  Verificando la fecha y hora que deben estar habilitados los botones de agregar y borrar cuenta mt5
def active_buttons_time():
    today = business_now()
    match today.weekday():
        case 4:
            if today.hour >= 15:
                return True
            else:
                return False
        case 5:
            return True
        case 6:
            if today.hour < 19:
                return True
            else:
                return False
        case _:
            return False
