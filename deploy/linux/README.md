# Despliegue de Fortuna303 en Linux (x86-64)

Objetivo: un VPS Linux con systemd, glibc 2.34 o superior, CPython 3.15.2 x64, PostgreSQL 18.6, Django y Granian. Nginx termina TLS; Granian escucha solo en `127.0.0.1:8001`. Los tres scripts existentes se ejecutan mediante tres timers y un servicio de plantilla. No necesita Celery, Redis, Wine ni MetaTrader5 nativo. No se ha instalado ni desplegado nada en un servidor real.

## Antes de instalar

- Elegir una distribución Linux mantenida que cumpla la versión de glibc/Python; instalar CPython 3.15.2 y PostgreSQL 18.6 desde fuentes verificadas. No instalar en la máquina de desarrollo Windows. Se comprobó con pip dry-run que `requirements.txt` resuelve ruedas Linux x86-64 para Python 3.15.2; falta comprobar la instalación y ejecución en el VPS real.
- Crear un usuario de servicio `fortuna303`, sin privilegios administrativos, y usar `/srv/fortuna303/app` para el checkout y `/srv/fortuna303/venv` para su entorno. Crear una base operativa exclusiva, usuario y permisos mínimos para Fortuna303 en PostgreSQL. No restaurar ni alterar `fortuna_local`, `fortuna303_migracion`, KatyShop303 ni crear bases por cada prueba. Si se importa un respaldo comercial, verificar titularidad y procedencia por separado.
- Guardar en `/etc/fortuna303/secret.json` el archivo de producción que exige `fortuna_303.settings.prod` (con "FORTUNA_ENVIRONMENT": "production", DB_NAME, HOST, PORT, USER y PASSWORD explícitos; véase fortuna_303/settings/production_database.py). Propiedad root:fortuna303, modo 0640; directorio 0750. No copiar el `secret.json` de desarrollo. Configurar claves PayPal Live y webhook de la cuenta del propietario, SMTP, reCAPTCHA y clave de cifrado estable. Usar `METAAPI_TOKEN` y `METAAPI_MOTHER_ACCOUNT_ID` (UUID exacto del proveedor conectado y expresamente autorizado); no guardar contraseña MT5 en configuración del servidor para leer la cuenta madre. Si no existe el proveedor, se mostrará historial no disponible, sin crear cuentas ni buscar otras estrategias automáticamente.
- Reservar `fortuna303.com`, configurar DNS y certificado HTTPS válido. Nginx solo debe publicar la web y estáticos; nunca el archivo privado, repositorio, respaldos o puerto 8001/5432. Confirmar `WEEKLY_TRADING_CLOSE` (Honduras) según cierre real del corredor. Los horarios incluidos son ejemplos para una hora de cierre de 16:00, no una autorización para iniciar jobs reales.

## Preparación de la publicación

Con las rutas anteriores y la identidad operativa autorizada:

```bash
cd /srv/fortuna303/app
/srv/fortuna303/venv/bin/python -B -m pip install -r requirements.txt
/srv/fortuna303/venv/bin/python -B -m pip check
export DJANGO_SETTINGS_MODULE=fortuna_303.settings.prod
export FORTUNA_SECRET_FILE=/etc/fortuna303/secret.json
export FORTUNA_TRUST_PROXY_HTTPS=1
export WEEKLY_TRADING_CLOSE=16:00  # ajustar al cierre autorizado
/srv/fortuna303/venv/bin/python -B manage.py check --deploy --fail-level WARNING
/srv/fortuna303/venv/bin/python -B manage.py migrate --plan
# Tras revisar el plan y autorizar el cambio en esa base operativa:
/srv/fortuna303/venv/bin/python -B manage.py migrate
/srv/fortuna303/venv/bin/python -B manage.py collectstatic --noinput
```

Asegurar exactamente un nivel inicial `0` con los valores comerciales aprobados y configurar el administrador del propietario. No ejecutar migraciones contra bases protegidas. Mantener código y venv legibles para servicio, estáticos legibles por nginx, secretos restringidos y respaldos fuera del webroot. Copiar `fortuna303.env.example` a `/etc/fortuna303/fortuna303.env` con permisos adecuados. Los valores de ruta y puerto deben coincidir en todos los archivos.

## Nginx y systemd

Copiar `fortuna303.nginx.conf` a la configuración nginx (p. ej. `/etc/nginx/conf.d/fortuna303.conf`) después de instalar el certificado. El proxy sobrescribe `X-Forwarded-Proto`, host y encabezados reenviados, y envía solo a loopback. `FORTUNA_TRUST_PROXY_HTTPS=1` es válido exclusivamente con ese aislamiento comprobado; no usar si el backend está expuesto. El cuerpo, las cabeceras de PayPal y el código de respuesta llegan a Django sin modificación. Comprobar con `nginx -t`. No registrar query strings, cookies, tokens ni cuerpos.

Copiar los cinco archivos `.service`/`.timer` a `/etc/systemd/system/` con propiedad root. Ejecutar `systemd-analyze verify /etc/systemd/system/fortuna303-web.service /etc/systemd/system/fortuna303-job@.service /etc/systemd/system/fortuna303-*.timer`, `systemctl daemon-reload` y validar la web con `systemctl start fortuna303-web.service` antes de habilitar servicios. Verificar HTTPS y el hostname canónico, redirección sin bucles, recursos estáticos, CSRF, cookies Secure, y que el puerto 8001 no acepte conexiones externas.

Cuando el propietario autorice el entorno productivo y estén comprobados los proveedores y horarios:

```bash
sudo systemctl enable --now fortuna303-web.service
sudo systemctl enable --now fortuna303-history.timer fortuna303-renewals.timer fortuna303-weekly.timer
systemctl list-timers 'fortuna303-*'
journalctl -u fortuna303-web.service
journalctl -u 'fortuna303-job@*.service'
```

El historial se ejecuta cada treinta minutos; renovaciones dos veces al día; cierre semanal después de la sincronización final. Un servicio oneshot ocupado no se vuelve a iniciar por el mismo timer. Los timers persistentes recuperan una ejecución tras interrupción; el semanal no es persistente para no facturar una semana equivocada tras una interrupción larga (reconciliar el período omitido). Los códigos de salida 1/2 requieren revisar job o perfil; no habilitar timers antes de validar operación. El webhook definitivo de PayPal Live debe registrarse en `https://fortuna303.com/webhook-paypal/` únicamente al desplegar. No ejecutar pagos Live para probar sin autorización.

Las plantillas no sustituyen una prueba real de puesta en producción: verificar credenciales, permisos, PostgreSQL, certificados, validación de MetaApi/CopyFactory, funcionamiento del scheduler y respaldos. Los pasos Windows históricos siguen documentados en README principal; ambos sistemas pueden usar los mismos scripts Python.
