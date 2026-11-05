
# Fortuna303

Fortuna303 utiliza **CPython 3.15.2 x64**, **Django 6.1.3**, **PostgreSQL 18.6**, **psycopg 3.3.7** con su wheel binaria y **Granian 2.8.7**. Usa el entorno existente de Fortuna303 e instala las dependencias con `pip install -r requirements.txt` desde ese entorno.

## Instalación y ejecución local

Desde Git Bash:

```bash
cd '/c/Users/Ronny/Desktop/Django projects/fortuna303'
PY='/c/Users/Ronny/Desktop/entornos/fortuna303/Scripts/python.exe'
"$PY" -B -c 'import sys, struct; print(sys.executable, sys.prefix, sys.version, struct.calcsize("P") * 8, sep="\n")'
"$PY" -B -m pip install -r requirements.txt
"$PY" -B -m pip check
"$PY" -B manage.py check
"$PY" -B manage.py runserver 127.0.0.1:8000 --noreload
```

`manage.py`, WSGI y ASGI cargan `fortuna_303.settings.development` de forma predeterminada. El perfil de desarrollo sirve las páginas públicas como vista previa de solo lectura. Utiliza las claves PostgreSQL existentes de `secret.json` y exige `fortuna_local` en loopback:5432. La conexión solicita transacciones de solo lectura. El perfil bloquea rutas con efectos y usa correo descartable. Para probar autenticación y pagos, usa la suite con datos sintéticos.

El arranque WSGI local puede comprobarse por separado:

```bash
"$PY" -B -m granian --interface wsgi --host 127.0.0.1 --port 8001 fortuna_303.wsgi:application
```

## Pruebas PostgreSQL

```bash
"$PY" -B manage.py test --settings=fortuna_303.settings.postgres_test --verbosity=2
```

El ejecutor exige PostgreSQL 18.6 y un rol autorizado para crear bases. Verifica el servidor local y la conexión a `postgres`, adquiere un bloqueo de sesión y crea `test_fortuna303` desde `template0`. Si ya existe esa base, aborta. Comprueba el OID y propietario de la base creada antes de migrar y de eliminarla. Usa correo en memoria, datos sintéticos y bloqueo de conexiones Python hacia proveedores. Ejecuta en serie, con una base nueva por ejecución.

La migración `payments.0003_stockplanpayment_forexplanpayment` se reconstruyó desde los modelos y el catálogo de F-01B. Crea las tablas Forex y Stock en una instalación vacía. En `fortuna_local` ya figura como aplicada y el plan de Django quedó vacío en la comprobación de solo lectura. Las bases `fortuna_local` y `fortuna303_migracion` están protegidas frente a migraciones y pruebas destructivas durante F-02.

## Configuración productiva

`fortuna_303.settings.prod` es un perfil explícito. Lee la configuración privada desde `FORTUNA_SECRET_FILE` o desde el `secret.json` de la raíz. Conserva los nombres de las claves existentes de base de datos, correo, Stripe, PayPal y MetaApi. Las claves de reCAPTCHA que antes estaban incrustadas ahora se suministran mediante `RECAPTCHA_PUBLIC_KEY` y `RECAPTCHA_PRIVATE_KEY` en el archivo privado de producción. El perfil fue comprobado con valores sintéticos. La disponibilidad real de los proveedores y el despliegue por IIS quedan para fases posteriores.

## Pagos en F-03

Cada checkout crea un `PaymentAttempt` local con propietario, servicio, importe USD, plan y, en renovaciones, el importe pendiente y su vencimiento. La referencia opaca `fp3_<uuid hexadecimal>` vincula la orden del proveedor con el intento. Los precios salen del nivel, del plan o del importe pendiente según el producto. Los reintentos reutilizan la orden y la clave de idempotencia. Los cambios de proveedor requieren que se confirme el cierre del intento anterior.

PayPal usa OAuth 2.0 y Orders v2. La vuelta del navegador muestra una confirmación. Solo un POST del propietario con CSRF puede solicitar la captura. Se vuelve a consultar la orden para comprobar comercio, referencia, importe, moneda y captura final. El webhook `/webhook-paypal/` verifica la firma mediante PayPal y permite conciliar capturas diferidas.

Stripe 16.1.0 envía `Stripe-Version: 2026-10-28.endive`. El webhook `/webhook-stripe/` verifica la firma sobre el cuerpo original. Usa el evento de tipo snapshot para localizar la sesión y consulta Checkout con la versión explícita para validar la acreditación. La versión del endpoint snapshot se selecciona en Workbench y se verifica por separado. [Versionado de Stripe](https://docs.stripe.com/sdks/set-version)

### Preparación del despliegue

- En la configuración privada productiva se conservan `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET`, `STRIPE_PRIVATE_KEY` y `STRIPE_ENDPOINT_SECRET`. Para PayPal, suministra `PAYPAL_MERCHANT_ID` del comercio receptor y `PAYPAL_WEBHOOK_ID` del webhook de la aplicación. Producción configura ambos proveedores en Live.
- En PayPal registra `PAYMENT.CAPTURE.COMPLETED`, `PAYMENT.CAPTURE.PENDING` y `PAYMENT.CAPTURE.DECLINED`. Comprueba que los eventos Live incluyen el ID de la orden relacionada y que el comercio, credenciales y webhook pertenecen a la misma aplicación.
- En Stripe Workbench confirma el modo, cuenta, URL y secreto del destino, y registra `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed` y `checkout.session.expired`. Verifica la versión anterior de la cuenta, la versión del destino snapshot y el formato de sus eventos. La versión anterior de la cuenta sigue pendiente de verificar.
- Antes del cambio de versión, concilia los checkouts en tránsito de ambos proveedores. Los eventos y redirecciones legados carecen de intento local y requieren conciliación separada. Un intento con creación ambigua y sin ID remoto deja de recrearse automáticamente tras cinco horas. Si el proveedor no confirma su estado terminal, conserva el intento para revisión.
- Las migraciones `payments.0004_secure_payment_references` y `users.0002_secure_payment_references` amplían columnas y agregan el registro de intentos, sin migración de datos. Se verificaron sobre PostgreSQL temporal vacío y sobre registros sintéticos del esquema previo. Las dos bases de referencia quedan protegidas frente a estas migraciones en F-03.
- La factura y el aviso administrativo se intentan después del commit. Un fallo de correo se registra y la acreditación se conserva. El administrador puede reenviar la factura según el tipo de pago. La aplicación no dispone de una cola durable para el envío ni automatiza reembolsos, disputas o reversos.

## Alcance y resultados de F-02

Se verificaron la resolución de dependencias, la creación desde cero de las 23 migraciones, el grafo, las tablas de pagos, las claves foráneas, la autenticación sintética, la resolución de URLs y el arranque HTTP local en Django y Granian. F-04 resolvió la advertencia de Django que F-02 había detectado en la ruta de reconexión.

MetaTrader5 queda para la última fase. Su carga diferida permite arrancar el sitio sin el paquete y el panel omite el historial del terminal cuando no está disponible. Las integraciones reales, los jobs y la compatibilidad operativa de trading quedan pendientes de validación. Los informes desde F-00 se conservan en el ZIP de auditoría.

## Seguridad de usuarios y MT5 en F-04

- El registro valida el correo, conserva las reglas de composición y aplica los validadores de contraseña de Django. Django autentica solo usuarios activos. Cerrar sesión, cambiar la contraseña y operar sobre MT5 requieren POST con CSRF. Al cambiar una contraseña se revocan las sesiones que usaban el hash anterior. La administración usa formularios de Django para guardar contraseñas con hash. Solo los superusuarios pueden dar de alta o editar usuarios y niveles. La administración de MT5 permite consultar registros según permisos y oculta la columna de credenciales.
- Cada código de seis caracteres se genera con aleatoriedad criptográfica y se almacena como HMAC asociado al usuario, al correo, al hash de contraseña y al propósito. Caduca a los diez minutos, se bloquea tras cinco intentos de código fallidos y se consume al completar la operación. Una solicitud nueva después de un minuto invalida la anterior. La recuperación usa la misma sesión del navegador y presenta una respuesta genérica. Las cuentas registradas en F-04 que sigan pendientes pueden solicitar un nuevo código de activación desde el formulario de recuperación. Las cuentas históricas inactivas requieren revisión individual por el administrador para distinguir pendientes de deshabilitadas.
- Las operaciones MT5 resuelven la cuenta dentro de las del usuario autenticado antes de contactar al proveedor. Las bajas archivan la cuenta y dejan consultable su historial en el panel del titular. El archivo queda fuera de las cuentas reconectables. Se rechaza una referencia remota compartida al intentar la baja. La contraseña de MT5 se lee como token Fernet ASCII o representación histórica de bytes. El analizador restringe la sintaxis y Fernet autentica el contenido antes de descifrarlo con la clave existente.
- `users.0003_verification_code` crea la tabla de desafíos y retira la columna de códigos legados. Conserva los usuarios, sus hashes y sus estados. `vps.0002_archive_mt5_accounts` amplía el campo cifrado y habilita el estado Archivado. Los tokens existentes y sus claves foráneas se conservan. La regresión aplica ambas migraciones desde un esquema vacío y repite la transición desde F-03 con usuarios, operaciones, gestión, pagos y suscripciones sintéticos.
- Producción permite únicamente `fortuna303.com` y conserva HTTPS, HSTS y cookies seguras. La reconexión usa `/reconnect-account-mt5/` y conserva la ruta histórica como alias POST. La interfaz envía el identificador concreto de la cuenta en la ruta. Antes de configurar `SECURE_PROXY_SSL_HEADER`, queda pendiente comprobar en IIS/ARR que sobrescribe el encabezado del cliente, entrega el valor esperado y limita el acceso directo al backend.

La suite final de PostgreSQL 18.6 descubrió, ejecutó y aprobó 67 pruebas, incluidas las 36 de F-02 y F-03. Hubo cero fallos, errores u omisiones. La prueba de migraciones ejecutó `makemigrations --check --dry-run` dentro de `test_fortuna303` sin detectar cambios. Pasaron también `pip check`, `manage.py check`, `manage.py check --deploy` con configuración sintética y `git diff --check HEAD`.

## Procesos automáticos en F-05

| Entrada | Frecuencia prevista | Trabajo |
| --- | --- | --- |
| `run_every_30_minutes.py` | Cada 30 minutos | Lee el historial de la cuenta MT5 conectada en MetaApi y guarda las operaciones y la gestión semanal. |
| `run_2_times_a_day.py` | Dos veces al día | Emite las renovaciones pendientes de VPS + Copytrading, Forex y Stock. Suspende VPS con más de cinco días de mora desde el vencimiento del importe pendiente y consulta retiros pendientes. |
| `run_friday.py` | Viernes al cierre del mercado | Emite la obligación de gestión con historial final y suspende tras dos semanas adeudadas. Puede repetirse para ese viernes hasta el inicio de la siguiente semana de gestión. |

El Programador de tareas define las horas exactas. La semana de gestión empieza el domingo a las 19:00 de Honduras y conserva el vencimiento del viernes. Los vencimientos mensuales de VPS y Forex usan el mes calendario, igual que el cálculo de VPS de F-03. Stock conserva la anualidad y la gestión conserva el 50 % de la ganancia neta cuando supera 0,01.

Para una instalación operativa autorizada, aplicar primero `vps.0003_job_history_and_mt5_actions` en la base operativa y ejecutar desde la raíz del repositorio con el Python existente. El perfil productivo usa la configuración privada existente del proyecto. También admite `FORTUNA_SECRET_FILE` si el despliegue ya separa la ubicación del archivo. Los scripts aceptan la ejecución directa por ruta desde otro directorio con el mismo perfil explícito.

```powershell
$pyFortuna = 'C:/Users/Ronny/Desktop/entornos/fortuna303/Scripts/python.exe'
$env:DJANGO_SETTINGS_MODULE = 'fortuna_303.settings.prod'
& $pyFortuna -B -m scripts_de_fortuna303.run_every_30_minutes
& $pyFortuna -B -m scripts_de_fortuna303.run_2_times_a_day
& $pyFortuna -B -m scripts_de_fortuna303.run_friday
```

La salida es 0 en una ejecución correcta, 1 si falló alguna cuenta o quedó un retiro pendiente y 2 si se rechazó el perfil. El perfil local de vista previa y las bases protegidas quedan excluidos del arranque. Para pruebas usar el ejecutor PostgreSQL y sus proveedores simulados. Los errores registran identificadores locales y los avisos por correo se envían tras el commit. Si el correo falla o el proceso se interrumpe después del commit, comprobar el registro existente y gestionar el aviso por separado.

### Cierre semanal en F-05B

Configurar `WEEKLY_TRADING_CLOSE` en el entorno del job como la hora autorizada del viernes, en formato `HH:MM` de Honduras (UTC−06:00). El operador debe confirmar que el corte cubre el cierre efectivo de los corredores atendidos y revisarlo si sus horarios cambian. El perfil de producción toma el valor de esa variable. Si falta o es inválido, el job registra qué configurar y termina con código 1.

Después del corte, ejecutar o esperar una sincronización completa y repetir el job del viernes dentro de la misma semana de gestión. La sincronización debe haber consultado el historial hasta un punto estrictamente posterior al corte y haber guardado la gestión del mismo titular, cuenta conectada y semana. Una acción remota pendiente o una reconexión posterior al punto de sincronización impide emitir la obligación. El job registra el usuario local y la fecha de los períodos sin confirmación y pospone las nuevas suspensiones semanales de esos usuarios para conservar acceso al historial. Los retiros iniciados se siguen conciliando por consulta. Si ya comenzó otra semana, revisar manualmente el período omitido. Las obligaciones existentes conservan su importe y sus referencias aunque cambie el historial.

### Historial y pagos

- Cada lectura exige que MetaApi confirme la sincronización, pagina el período y valida cuenta, datos, operaciones de apertura y cierre e identificadores. Por cuenta y semana, PostgreSQL registra las posiciones con clave estable. Una operación legada del período se vincula si su apertura coincide de forma unívoca. Una omisión de datos ya vistos o un vínculo ambiguo detiene la escritura. Los lotes vacíos completos de semanas sin operaciones se aceptan. La transacción guarda operaciones, gestión y punto de lectura juntos. Los puntos de lectura descartan respuestas antiguas y las cuentas archivadas conservan su historial.
- Los métodos de historial de alto nivel del SDK Python 29.1.1 descartan `accountId`. El job valida el identificador en la respuesta RPC original contra el ID exacto al que el SDK envió la solicitud, que debe ser la cuenta verificada o una réplica de esa cuenta registrada en MetaApi. La comprobación se aplica a cada página y consulta por posición.
- Ante un fallo, repetir la lectura en la misma semana. Si una interrupción cruzó el corte semanal, verificar con MetaApi el intervalo omitido y las gestiones afectadas antes de autorizar una recuperación histórica. Conservar el saldo de cierre y los datos originales de ese período para esa conciliación. Si la gestión ya tiene una obligación o pertenece a otra cuenta, se conserva su saldo y se registra cualquier discrepancia que requiera revisión.
- Los jobs de emisión y el checkout comparten el bloqueo PostgreSQL del titular. La emisión consulta el estado y período vigentes bajo el bloqueo. Forex se controla por plan y gestión por período y titular. Una cuenta archivada queda fuera del historial automático, la gestión nueva de esa cuenta, la suspensión y la reconexión. La renovación VPS sigue a la suscripción del titular.

### Conciliación con MetaApi y CopyFactory

1. Identificar la acción local en el registro y buscar la fila `Mt5Action` en la base operativa con acceso autorizado. Revisar su tipo, hora, usuario, cuenta, estado anterior y referencias. `finished_at` vacío indica que la acción sigue pendiente.
2. Para una suspensión, repetir el job. Para una desvinculación, repetir la solicitud desde la cuenta autorizada. Con una acción pendiente la aplicación consulta la referencia original. Una respuesta de cuenta ausente permite finalizar localmente, conservando las operaciones y el identificador anterior. Si la cuenta sigue presente o la consulta falla, la acción permanece pendiente. Revisar el estado con el proveedor y la deuda antes de autorizar cualquier retiro adicional.
3. Para alta o reconexión, localizar en MetaApi el identificador guardado o la etiqueta `fortuna-<uuid de la acción sin guiones>`. Verificar cuenta, servidor, saldo, estado y suscriptor de CopyFactory, incluida la estrategia y el multiplicador. Dejar la fila pendiente hasta que una revisión autorizada confirme cómo conservar o resolver la cuenta remota y su vínculo local. Evitar nuevos aprovisionamientos mientras exista incertidumbre. Si el problema fue que faltaba una estrategia, revisar la configuración del proveedor antes de autorizar una reparación. Las cuentas activas que MetaApi reporte sin despliegue requieren revisión operativa antes de recuperar el historial.

En la validación productiva posterior, comprobar la zona y los disparadores efectivos del Programador de tareas, la paridad del historial y de los importes con los corredores reales, los roles y la estrategia de CopyFactory, la eliminación remota y su visibilidad en consultas, y la entrega de correo. La aprobación de las pruebas sintéticas deja esas verificaciones para una intervención autorizada.

El entorno de pruebas usa correo en memoria, respuestas de proveedores simuladas y bloqueo de red. El correo de recuperación se envía de forma síncrona, por lo que persiste una posible diferencia de tiempos pese a la respuesta HTTP uniforme. La conciliación tras un fallo entre MetaApi y el commit local, la entrega real de correo y la compatibilidad del terminal quedan pendientes de verificación operativa.
