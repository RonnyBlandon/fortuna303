# Fortuna303

Entorno existente de Fortuna303 con CPython 3.15.2 x64, Django 6.1.4, PostgreSQL 18.6, psycopg 3.3.7 y Granian 2.8.7. Se conserva un único requirements.txt. Django 6.1.4 incorpora las siete correcciones de seguridad publicadas el 2 de diciembre de 2026. [Notas oficiales](https://docs.djangoproject.com/en/6.1/releases/6.1.4/).

## Ejecutar en local

Con el entorno virtual de Fortuna303 activado, desde la raíz del proyecto:

```bash
python manage.py runserver 127.0.0.1:8017
```

Abre [Fortuna303](http://127.0.0.1:8017/) y entra con tu cuenta habitual. No necesitas variables adicionales, compradores especiales ni casillas de prueba. Desarrollo usa la base `fortuna_local`, las credenciales PayPal Sandbox del `secret.json` y el checkout alojado de PayPal (sin dinero real). Los correos se imprimen en la consola salvo que se habilite SMTP explícitamente; el trading local no aprovisiona cuentas externas. Producción se selecciona en el servicio de despliegue Linux, no desde este comando.

La configuración privada conserva `DB_NAME=fortuna_local`, loopback y el puerto 5432. La clave local es estable y exclusiva de desarrollo. El perfil de producción mantiene su propia base y credenciales.

## Estado de fortuna_local

`fortuna_local` es la base persistente de desarrollo en PostgreSQL 18.6, `127.0.0.1:5432`. Tiene las 37 migraciones aplicadas, incluidas `payments.0011_simulated_order_status` y `vps.0004_mt5_simulated_resource`. El servidor web de desarrollo usa exclusivamente `fortuna_local` y la regresión automatizada usa exclusivamente `test_fortuna303`. `fortuna303_migracion` es la referencia histórica protegida.

El catálogo inicial tiene un único nivel `0`, requerido por el registro, con saldo de USD 3.000 a 10.000 y precio mensual de USD 70 para VPS + Copytrading. Las migraciones crean los tipos de contenido y permisos de Django. Los compradores, pagos, suscripciones y cuentas MT5 de demostración se generan al recorrer la aplicación con compradores nuevos.

### Administración local

Entra al [panel administrativo](http://127.0.0.1:8017/admin/) con la cuenta personal del propietario ya habilitada y su contraseña habitual. Las facturas pagadas solo se consultan o reenvían; no pueden editarse ni eliminarse desde el administrador.

## Formularios, correo y pagos de prueba

Si `LOCAL_SMTP_RECIPIENT` está configurado en el `secret.json` privado, el arranque normal envía los correos de ese comprador mediante Gmail TLS. `FORTUNA_EMAIL_MODE=console` permite trabajar sin envíos externos; `FORTUNA_SMTP_RECIPIENT` permite seleccionar explícitamente el único buzón local autorizado. La confirmación de un pago PayPal Sandbox nuevo de ese comprador envía la factura al comprador y el aviso al remitente administrativo configurado. Los demás avisos administrativos y Contacto quedan en consola. Producción mantiene su configuración independiente.

Los correos de pago confirmado usan HTML responsive, texto alternativo y logo incorporado. El recibo del cliente muestra servicio, importe, vigencia, método y referencia, con acceso a sus pagos; el aviso administrativo permite abrir el registro en el Admin. Son comprobantes de pago no fiscales, no facturas autorizadas por el SAR. No requieren PDF ni modificaciones de base de datos.

Si ya tienes una cuenta inactiva, abre **Recuperar cuenta** desde el inicio de sesión, indica tu correo y usa el enlace incluido en el mensaje de activación. Si el envío falla, la interfaz local muestra un aviso y puedes volver a solicitar el código tras un minuto. Una cuenta activa recibe un código para cambiar la contraseña en la misma sesión del navegador. En desarrollo los formularios y videos se muestran como en producción. Si no hay claves reCAPTCHA v3 locales, los formularios no incluyen la casilla artificial; producción conserva Google reCAPTCHA.

PayPal es el único método de pago para compras y renovaciones. El modo local predeterminado es PayPal Sandbox alojado. `FORTUNA_PAYPAL_MODE=simulated` se conserva como opción para pruebas aisladas sin conexión a PayPal; esas facturas llevan procedencia **Simulado**.

Las cuentas locales activas pueden comprar sin una marca especial. `FORTUNA_SANDBOX_BUYERS` es opcional y solo restringe compradores para una sesión específica de QA; si se establece, mantiene la autorización explícita de esas cuentas. Las obligaciones conservan su procedencia **Simulado** o **Sandbox**. Usa el modo correspondiente si necesitas operar datos históricos de pruebas.

### Recorrido local de compra y trading

Solo para reproducir pruebas sintéticas antiguas con fechas fijas, configura el modo simulado y su comprador explícito en lugar del arranque normal. En PowerShell:

```powershell
$fortunaPython = 'C:\Users\Ronny\Desktop\entornos\fortuna303\Scripts\python.exe'
$env:FORTUNA_PAYPAL_MODE = 'simulated'
$env:FORTUNA_EMAIL_MODE = 'console'
$env:FORTUNA_SANDBOX_BUYERS = 'comprador-demo@example.invalid'
$env:FORTUNA_SANDBOX_BALANCE = '5000'
$env:FORTUNA_MANUAL_ORIGIN = 'http://127.0.0.1:8017'
$env:FORTUNA_SANDBOX_NOW = '2026-12-06T22:30:00-06:00'
& $fortunaPython -B manage.py runserver 127.0.0.1:8017
```

Registra al comprador, actívalo desde el correo en consola y compra **VPS + Copytrading**. Aprueba la orden en la pantalla local. En el panel vincula un número MT5 ficticio distinto para cada comprador, el servidor `Fortuna-Demo` y la contraseña de demostración `fortuna-demo`. El balance configurado debe quedar dentro del intervalo del nivel de la cuenta. El panel muestra las cuentas y operaciones simuladas. Se usan las mismas reglas de titularidad, saldo, deuda y horario que en el flujo comercial.

En otra terminal desde el repositorio, configura las mismas variables y usa el mismo intérprete. Cada comando ejecuta uno de los procesos existentes sobre un comprador autorizado y comprueba la identidad de `fortuna_local`.

```powershell
& $fortunaPython -B manage.py sandbox_service history --buyer comprador-demo@example.invalid
$env:FORTUNA_SANDBOX_NOW = '2026-12-11T16:00:00-06:00'
& $fortunaPython -B manage.py sandbox_service history --buyer comprador-demo@example.invalid
& $fortunaPython -B manage.py sandbox_service weekly --buyer comprador-demo@example.invalid
$env:FORTUNA_SANDBOX_NOW = '2027-01-06T16:00:00-06:00'
& $fortunaPython -B manage.py sandbox_service renewals --buyer comprador-demo@example.invalid
$env:FORTUNA_SANDBOX_NOW = '2027-02-12T16:00:00-06:00'
& $fortunaPython -B manage.py sandbox_service renewals --buyer comprador-demo@example.invalid
```

Con esas fechas, el último comando suspende la conexión por mora si la renovación sigue pendiente. Reinicia el servidor web con la misma fecha simulada para recorrer el pago de renovación, reconexión, desvinculación y baja. Mantén un orden cronológico para las pruebas del mismo comprador. `FORTUNA_SANDBOX_NOW` fija fechas de negocio y el horario de desvinculación en Honduras. La seguridad de inicio de sesión, los códigos y los tiempos de captura conservan el reloj real. Quita la variable para volver al reloj normal. `WEEKLY_TRADING_CLOSE` admite `HH:MM` y por defecto es `15:00` en desarrollo.

`FORTUNA_SANDBOX_TRADING_FAULT` acepta `terminal`, `provision`, `connection`, `copy`, `history` y `remove`. Arranca el proceso con el escenario deseado, repite la acción y consulta el estado. Arranca sin esa variable para ensayar la recuperación. La vinculación o reconexión simulada reusa la acción pendiente si coinciden comprador, cuenta y solicitud. La eliminación simulada conserva evidencia de que el recurso fue retirado. Los procesos productivos siguen reservados a su perfil y a recursos operativos.

### PayPal Sandbox auténtico con SMTP

Arranca este modo desde PowerShell. El puerto 8017 permite mantener otra instancia local en el 8000. Usa el correo autorizado para registrarte desde la interfaz y confirma la dirección con el código recibido. En el checkout alojado, inicia sesión con un comprador de PayPal Sandbox y usa un medio de pago de prueba. Las compras quedan registradas con procedencia **Sandbox** y MT5, MetaApi y CopyFactory usan adaptadores simulados.

```powershell
Set-Location -LiteralPath 'C:\Users\Ronny\Desktop\Django projects\fortuna303'
$fortunaPython = 'C:\Users\Ronny\Desktop\entornos\fortuna303\Scripts\python.exe'
$env:DJANGO_SETTINGS_MODULE = 'fortuna_303.settings.development'
$env:FORTUNA_MANUAL_ORIGIN = 'http://127.0.0.1:8017'
$env:FORTUNA_EMAIL_MODE = 'smtp'
$env:FORTUNA_SMTP_RECIPIENT = (Read-Host 'Correo autorizado para recibir las pruebas').Trim()
$env:FORTUNA_PAYPAL_MODE = 'sandbox'
$env:FORTUNA_SANDBOX_BUYERS = $env:FORTUNA_SMTP_RECIPIENT
$env:FORTUNA_SANDBOX_BALANCE = '5000'
Remove-Item -LiteralPath Env:FORTUNA_SANDBOX_NOW,Env:FORTUNA_SANDBOX_TRADING_FAULT -ErrorAction SilentlyContinue
& $fortunaPython -B manage.py runserver 127.0.0.1:8017
```

Abre el [registro local de Fortuna303](http://127.0.0.1:8017/user-register/). La autenticación OAuth de PayPal Sandbox respondió correctamente con las credenciales existentes. La aprobación y captura con un comprador de PayPal Sandbox se comprueban en el checkout alojado. La configuración actual carece del identificador de webhook. El comercio puede identificarse en la respuesta de creación de la orden. Para verificar eventos auténticos se requiere el ID del webhook y una URL HTTPS accesible desde PayPal.

El SMTP real se verificó después de renovar la contraseña de aplicación de Gmail. Para usar consola en lugar de SMTP, inicia el servidor sin variables y solicita otro código desde **Recuperar cuenta**.

| Campos | Uso |
| --- | --- |
| PAYPAL_SANDBOX_CLIENT_ID, PAYPAL_SANDBOX_CLIENT_SECRET | Credenciales del comercio Sandbox para habilitar el checkout. |
| PAYPAL_SANDBOX_MERCHANT_ID | Identidad del vendedor. Si falta, la respuesta autenticada de creación debe identificarlo y queda fijado en el intento. |
| PAYPAL_SANDBOX_WEBHOOK_ID | Identificador del webhook de la aplicación Sandbox. |
| RECAPTCHA_DEV_PUBLIC_KEY, RECAPTCHA_DEV_PRIVATE_KEY | Par v3 opcional en el modo PayPal Sandbox auténtico. |

Desarrollo usa los campos Sandbox y rechaza valores de PayPal que coincidan con sus correspondientes identificadores o credenciales Live. Producción usa los campos `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET`, `PAYPAL_MERCHANT_ID` y `PAYPAL_WEBHOOK_ID` de su propia configuración. Las pruebas automatizadas usan respuestas sintéticas.

Conserva la cuenta, la aplicación REST y las credenciales PayPal existentes del propietario. El ID Sandbox del vendedor es opcional si la respuesta autenticada de creación identifica el comercio y permite fijarlo en el intento. Si PayPal omite esa identificación, completa únicamente `PAYPAL_SANDBOX_MERCHANT_ID` desde la cuenta Business Sandbox existente. El ID del webhook se necesita para validar eventos auténticos.

El retorno de PayPal inicia un POST con CSRF y tiene un máximo persistente de tres ciclos y 15 segundos de espera visible. Recargar, volver al historial o abrir otra pestaña conserva el presupuesto. Fortuna303 verifica la orden original, el receptor, el importe USD y la captura final antes de acreditar una factura. Los webhooks autenticados pueden confirmar un resultado después del plazo. Abrir otra vez el checkout muestra el intento activo del mismo servicio y período. Otras obligaciones siguen disponibles. [Orders v2](https://developer.paypal.com/api/orders/v2) · [Webhooks de PayPal](https://developer.paypal.com/api/rest/webhooks/rest/)

### Finalización, cancelación y conciliación

Cuando se agota el plazo automático, el titular puede pulsar **Finalizar pago en PayPal** si el historial registrado permite solicitar la captura. El mismo POST sirve tras una nueva aprobación iniciada mediante un enlace autorizado de **Continuar con PayPal**. En ambos casos se verifica que PayPal confirme la orden original como `APPROVED` sin capturas y que la obligación siga habilitada. Se registra la autorización explícita antes de enviar la captura y se mantiene el presupuesto consumido. Una consulta administrativa, una recarga y una visita al historial solo muestran o concilian los resultados observados.

Para repetir una captura cuyo resultado quedó incierto, Fortuna303 consulta primero la orden, conserva la clave original y aplica un límite local de cinco minutos desde la primera solicitud registrada. Una captura pendiente en PayPal, un envío fuera de plazo, un intento histórico cuyo envío no se pudo verificar y una finalización explícita ya enviada quedan para consulta y revisión. La retención real de la clave, la nueva aprobación y los rechazos de financiación en el checkout alojado quedan pendientes de prueba autorizada en Sandbox. [Captura en Orders v2](https://developer.paypal.com/api/orders/v2/orders-capture) · [Estados de Orders v2](https://developer.paypal.com/api/orders/v2/definitions/order_status/) · [Idempotencia](https://developer.paypal.com/api/rest/reference/idempotency/) · [Rechazos de financiación](https://developer.paypal.com/docs/multiparty/checkout/standard/customize/handle-funding-failures/)

El retorno de cancelación consulta la orden original mediante POST con CSRF. El comprador puede volver a solicitar esa consulta después de agotar los ciclos, con una espera de 30 segundos entre solicitudes explícitas. Una cancelación bloquea la captura automática. Una orden `VOIDED` sin captura o un rechazo terminal autenticado permite cerrar el intento. Un rechazo de financiación recuperable permanece pendiente de revisión.

Un superusuario puede usar **Conciliar intento con el proveedor** para consultar el resultado de PayPal. Si falta el ID remoto, la acción puede recibir el identificador original. Una creación ambigua reciente también puede repetirse durante cinco horas cuando coinciden el cuerpo y el ámbito de la solicitud original, con la misma clave de creación. Si una obligación presenta una discrepancia, los webhooks y Admin conservan la evidencia de cobros adicionales para revisión sin acreditar otra factura. Una orden alojada que ya recibió el navegador sigue bajo control del proveedor.

### Historial del proveedor retirado

Las facturas e intentos Stripe conservan el método original y sus identificadores. Mis pagos y Admin muestran la información a los titulares y operadores autorizados. Un intento Stripe abierto, un cierre sin confirmación suficiente o una discrepancia bloquean otra compra PayPal de la misma obligación. Admin identifica esos intentos como **Stripe · retirado** en el filtro **Revisión financiera**. La antigua URL de webhook responde localmente con 404 y los retornos identificados abren el historial local.

Para resolver posteriormente un intento se necesita evidencia obtenida por un operador autorizado desde una fuente autorizada. Debe relacionar la cuenta comercial, el ID de sesión u orden, la transacción, el importe y la moneda con la obligación original, y demostrar un cobro efectivo o el estado final sin cobro. Una exportación oficial conciliada o una confirmación verificable del proveedor puede servir para ese procedimiento. Una sesión antes entregada puede seguir activa en el proveedor. Retirar la integración local no confirma su expiración. Los intentos conservan su estado hasta un procedimiento de conciliación autorizado.

El propietario puede retirar de la configuración privada los campos obsoletos `STRIPE_PUBLIC_KEY`, `STRIPE_PRIVATE_KEY`, `STRIPE_ENDPOINT_SECRET`, `STRIPE_SANDBOX_PUBLIC_KEY`, `STRIPE_SANDBOX_PRIVATE_KEY`, `STRIPE_SANDBOX_ENDPOINT_SECRET` y la variable `FORTUNA_STRIPE_SANDBOX_ENDPOINT_SECRET`. La revisión solo usa el registro histórico y la evidencia autorizada.

El origen predeterminado de retorno es `http://127.0.0.1:8017`. Solo si usas otro puerto, ajusta `FORTUNA_MANUAL_ORIGIN`. Admite localhost o loopback HTTP con puerto explícito.

## Regresión automatizada

Desde el entorno activado:

```bash
python -B manage.py test --settings=fortuna_303.settings.postgres_test --verbosity=2
python -B -m pip check
```

El ejecutor verifica PostgreSQL 18.6 y el rol local en postgres, adquiere un bloqueo y crea únicamente test_fortuna303 desde template0. Rechaza bases temporales preexistentes, keepdb y paralelismo. Valida identidad y propiedad antes de migrar y eliminar la base temporal. Usa datos sintéticos, correo en memoria y bloquea conexiones Python hacia proveedores.

Los apartados siguientes registran decisiones de fases anteriores. Las instrucciones vigentes para desarrollo están en el recorrido Sandbox anterior.

## Configuración productiva

`fortuna_303.settings.prod` requiere `FORTUNA_SECRET_FILE` apuntando a un archivo privado distinto de `secret.json` local, con `"FORTUNA_ENVIRONMENT": "production"` y los campos de conexión existentes `DB_NAME`, `HOST`, `PORT`, `USER` y `PASSWORD` explícitos. Rechaza bases protegidas, de pruebas, de mantenimiento y de KatyShop303, así como variables libpq de enrutamiento y nombres de conexión compuestos. Antes de las operaciones, coteja los parámetros efectivos del controlador y la identidad del servidor, la base y el rol. Se admite loopback si es el servidor configurado. WSGI, ASGI y los jobs comparten el perfil y su comprobación de conexión. Las claves de reCAPTCHA se suministran mediante `RECAPTCHA_PUBLIC_KEY` y `RECAPTCHA_PRIVATE_KEY` en el archivo productivo.

`fortuna_local` y sus respaldos quedan fuera de las importaciones productivas. Cualquier traslado comercial requiere un procedimiento independiente que verifique la procedencia de los registros. El perfil productivo se comprobó con configuración sintética. La comprobación contra la infraestructura real y el despliegue (Linux preferido; Windows como alternativa histórica) quedan para fases posteriores.

### Publicación preferida en Linux

El propietario prevé utilizar un VPS Linux x86-64. Se prepararon [las plantillas de systemd, Nginx y la guía de despliegue](deploy/linux/README.md); los tres scripts Python se conservan. El historial de la cuenta madre se obtiene en modo de solo lectura desde el proveedor MetaApi identificado por `METAAPI_MOTHER_ACCOUNT_ID` dentro de la configuración privada de producción. No exige terminal MetaTrader5 local. Si falta esa cuenta o no está conectada y autorizada, el historial se muestra no disponible, sin aprovisionar cuentas ni operar. La fecha comercial usa Honduras con independencia de la zona horaria del servidor. Para TLS terminado en Nginx, `FORTUNA_TRUST_PROXY_HTTPS=1` se activa exclusivamente tras comprobar que el proxy sobrescribe `X-Forwarded-Proto` y que el backend escucha solo en loopback.

### Publicación futura en Windows Server 2022 (alternativa histórica)

Los siguientes pasos corresponden a una intervención de despliegue autorizada.
Mantén directorios, entorno, identidad de ejecución, ACL, logs y rol PostgreSQL
propios de Fortuna303. Usa una base operativa identificada explícitamente en
PostgreSQL 18.6. Concede lectura del archivo privado y la clave TLS solo a la
identidad que los necesita. Mantén ambos fuera del directorio publicado por IIS.
Conserva una `SECRET_KEY` aleatoria y estable. Verifica que exista exactamente un
nivel `account_level="0"` con los valores comerciales aprobados antes de abrir
el registro.

Ejecuta esta secuencia desde la raíz de la futura versión. Usa rutas del
servidor y un certificado backend válido para el nombre que use ARR.

```powershell
$pyFortuna = '<ruta del entorno Fortuna303>\Scripts\python.exe'
$env:DJANGO_SETTINGS_MODULE = 'fortuna_303.settings.prod'
$env:FORTUNA_SECRET_FILE = '<ruta privada absoluta de Fortuna303>'
& $pyFortuna -B -m pip check
& $pyFortuna -B manage.py check --deploy --fail-level WARNING
& $pyFortuna -B manage.py collectstatic --noinput
& $pyFortuna -B -m granian --interface wsgi --host 127.0.0.1 --port 8001 --workers 1 --backpressure 16 --ssl-certificate '<certificado backend PEM>' --ssl-keyfile '<clave backend PKCS#8 PEM>' fortuna_303.wsgi:application
```

`8001`, un worker y `16` son valores de partida para verificar en el servidor.
Reserva un puerto exclusivo y mide capacidad antes de fijarlos. El comando
ejecuta Granian en primer plano. En la intervención de despliegue, comprueba
parada y arranque bajo la identidad y el supervisor que vayan a utilizarse.

1. En IIS 10, usa un sitio y enlace HTTPS exclusivos para `fortuna303.com`,
   con certificado público válido. Redirige HTTP al host canónico mediante
   URL Rewrite. Configura el proxy de ARR y aplica la regla de reescritura al
   sitio de Fortuna303. Evalúa el impacto antes de tocar opciones globales de ARR.
2. Mapea `/static/` a `STATIC_ROOT` como directorio virtual de solo lectura.
   Excluye `^static(?:/|$)` de la regla de proxy y deja que IIS devuelva 404
   para un recurso estático ausente. Mantén desactivados los listados y verifica
   los MIME de CSS, JS, fuentes, SVG e imágenes. Revisa las rutas públicas
   históricas antes de habilitar multimedia. Conserva los archivos históricos
   y publica solo las rutas y los archivos expresamente aprobados.
3. Para las demás rutas, reescribe `^(.*)$` al backend HTTPS
   `https://<nombre-backend>:8001/{R:1}` con consulta preservada y
   `stopProcessing`. El nombre backend debe resolver a loopback en el
   servidor y su certificado debe ser de confianza para ARR. Conserva el
   encabezado `Host: fortuna303.com` hacia Django. Limita Granian a loopback
   y comprueba que una petición desde otra máquina no alcance su puerto.
4. Comprueba que IIS descarta o sobrescribe los encabezados reenviados del
   cliente, como `Forwarded` y `X-Forwarded-Proto`. Con TLS en ambos tramos,
   Django determina HTTPS por el esquema WSGI de Granian. Mantén
   `SECURE_PROXY_SSL_HEADER` sin configurar. Si se propone descargar TLS
   hacia un backend HTTP, esa variante requiere verificar primero la
   reescritura confiable y la separación del backend para evitar bucles o
   aceptar un encabezado falsificado. [ARR y TLS al backend](https://learn.microsoft.com/en-us/iis/extensions/configuring-application-request-routing-arr/http-load-balancing-using-application-request-routing) · [Encabezados con URL Rewrite](https://learn.microsoft.com/en-us/iis/extensions/url-rewrite-module/setting-http-request-headers-and-iis-server-variables)
5. Desde fuera del servidor comprueba la redirección sin bucles, host válido,
   CSRF del mismo origen, cookies `Secure`, encabezados y errores 400,
   403, 404 y 500. Mantén el cuerpo de los webhooks intacto y conserva las
   cabeceras de firma, los códigos de respuesta y los redirects de la aplicación.
   Revisa la política de errores de IIS para que conserve la respuesta de Django.
   `CSRF_TRUSTED_ORIGINS` se deja vacío para el único origen canónico. Si se
   aprueba otro origen, define y verifica su esquema y host exactos.
6. Verifica que los logs de IIS, ARR, Granian y las tareas no guarden
   cuerpos, cookies, cabeceras de autorización, credenciales ni consultas
   con tokens. En particular, excluye `cs-uri-query` de los logs W3C.
   Evita habilitar trazas de proveedores o acceso detallado sin filtros.
   Confirma retención, permisos y alertas. El perfil de producción usa SMTP
   con TLS y claves privadas de reCAPTCHA. Valida la configuración efectiva
   de SMTP, reCAPTCHA y los dos proveedores Live en su intervención autorizada.

### Ensayo de migración antes de publicar

1. Con autorización específica, restaura un respaldo verificado a una base
   separada, con nombre y rol distintos y con correo y proveedores bloqueados.
   Registra versión, identidad, OID, catálogo, filas de `django_migrations` y
   copias de referencia. Conserva la restauración histórica protegida.
2. Compara el grafo de esta versión con el historial restaurado y ejecuta
   `manage.py showmigrations --plan` y `manage.py migrate --plan` contra la
   copia. Confronta el catálogo real con la migración Forex/Stock reconstruida
   y verifica la titularidad de los pagos de gestión identificados en F-01B.
   Si el historial y el catálogo discrepan, detén el ensayo y concilia los
   registros antes de aplicar operaciones o marcar migraciones.
3. Aplica `migrate` en la copia tras revisar el plan. Comprueba conservación de
   recuentos, estados, hashes, referencias de pago, cuentas cifradas, vínculos
   MT5, operaciones, suscripciones, secuencias y claves foráneas. Verifica
   `makemigrations --check --dry-run` y prueba el arranque aislado.
   Mide la ventana y ensaya restaurar el respaldo en caso de fallo.
   La migración del código de verificación legado retira su columna.

F-06 aplicó 28 migraciones desde cero y verificó transiciones históricas
sintéticas en `test_fortuna303`. El ensayo con la copia controlada se mantiene
pendiente.

## Registro de pagos

El checkout registra un `PaymentAttempt` con propietario, servicio, importe USD, plan y, en renovaciones, el importe pendiente y su vencimiento. La referencia opaca `fp3_<uuid hexadecimal>` vincula la orden del proveedor con el intento. Los precios salen del nivel, del plan o del importe pendiente según el producto. F-08F presenta el intento que sigue activo y reserva otra orden únicamente tras comprobar el cierre sin pago.

PayPal usa OAuth 2.0 y Orders v2. El retorno inicia un POST del propietario con CSRF para solicitar la captura cuando corresponde. Se vuelve a consultar la orden para comprobar comercio, referencia, importe, moneda y captura final. El webhook `/webhook-paypal/` verifica la firma mediante PayPal y permite conciliar capturas diferidas.

### Preparación del despliegue

- El propietario configura una sola aplicación de PayPal Live con credenciales, comercio receptor y webhook de la misma cuenta autorizada.
- En esa aplicación registra `PAYMENT.CAPTURE.COMPLETED`, `PAYMENT.CAPTURE.PENDING` y el evento de rechazo que corresponda, `PAYMENT.CAPTURE.DECLINED` o `PAYMENT.CAPTURE.DENIED`. Verifica que el evento incluye el identificador de la orden asociada. Registra también `PAYMENT.CAPTURE.REFUNDED`, `PAYMENT.REFUND.PENDING` y `PAYMENT.REFUND.FAILED` para conciliar devoluciones.
- Antes del cambio de versión, concilia las órdenes PayPal en tránsito y conserva las órdenes y referencias históricas para revisión según el procedimiento indicado.

- Las migraciones `payments.0004_secure_payment_references` y `users.0002_secure_payment_references` amplían columnas y agregan el registro de intentos, sin migración de datos. Se verificaron sobre PostgreSQL temporal vacío y sobre registros sintéticos del esquema previo. Las dos bases de referencia quedan protegidas frente a estas migraciones en F-03.
- La factura y el aviso administrativo se intentan después del commit. Un fallo de correo se registra y la acreditación se conserva. El administrador puede reenviar la factura según el tipo de pago. La aplicación no dispone de una cola durable para el envío ni automatiza disputas o reversos. Los reembolsos PayPal se gestionan desde Admin.

## Alcance y resultados de F-02

Se verificaron la resolución de dependencias, la creación desde cero de las 23 migraciones, el grafo, las tablas de pagos, las claves foráneas, la autenticación sintética, la resolución de URLs y el arranque HTTP local en Django y Granian. F-04 resolvió la advertencia de Django que F-02 había detectado en la ruta de reconexión.

Desde la preparación Linux, no se requiere el paquete MetaTrader5 nativo: el historial de la cuenta madre usa MetaApi mediante una cuenta proveedora explícita. Las integraciones reales de trading, los jobs en el VPS y el despliegue quedan pendientes de validación operativa. El ZIP de auditoría reúne los informes históricos disponibles.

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
| `run_2_times_a_day.py` | Dos veces al día | Emite las renovaciones pendientes de VPS + Copytrading, Forex y Stock. Suspende VPS si la renovación sigue pendiente tras cinco días completos desde el vencimiento del período ya pagado (al sexto día) y consulta retiros pendientes. |
| `run_friday.py` | Viernes al cierre del mercado | Emite la obligación de gestión con historial final y suspende tras dos semanas adeudadas. Puede repetirse para ese viernes hasta el inicio de la siguiente semana de gestión. |

El Programador de tareas define las horas exactas. La semana de gestión empieza el domingo a las 19:00 de Honduras y conserva el vencimiento del viernes. Los vencimientos mensuales de VPS y Forex usan el mes calendario, igual que el cálculo de VPS de F-03. Stock conserva la anualidad y la gestión conserva el 50 % de la ganancia neta cuando supera 0,01.

Para una instalación operativa autorizada, aplicar primero `vps.0003_job_history_and_mt5_actions` y las migraciones de aislamiento en la base operativa. Ejecutar con el Python de Fortuna303, el perfil explícito `fortuna_303.settings.prod` y `FORTUNA_SECRET_FILE`. Los scripts aceptan la ejecución directa por ruta desde otro directorio con ese mismo perfil.

```powershell
$pyFortuna = 'C:/Users/Ronny/Desktop/entornos/fortuna303/Scripts/python.exe'
$env:DJANGO_SETTINGS_MODULE = 'fortuna_303.settings.prod'
& $pyFortuna -B -m scripts_de_fortuna303.run_every_30_minutes
& $pyFortuna -B -m scripts_de_fortuna303.run_2_times_a_day
& $pyFortuna -B -m scripts_de_fortuna303.run_friday
```

La salida es 0 en una ejecución correcta, 1 si falló alguna cuenta o quedó un retiro pendiente y 2 si se rechazó el perfil. El perfil local de vista previa y las bases protegidas quedan excluidos del arranque. Para pruebas usar el ejecutor PostgreSQL y sus proveedores simulados. Los errores registran identificadores locales y los avisos por correo se envían tras el commit. Si el correo falla o el proceso se interrumpe después del commit, comprobar el registro existente y gestionar el aviso por separado.

### Propuesta para el Programador de tareas

Define una tarea por script. En cada acción, usa como programa el Python x64
del entorno Fortuna303, como argumentos `-B -m scripts_de_fortuna303.<módulo>`
y como directorio de inicio la raíz de la versión. La identidad de ejecución
debe recibir `DJANGO_SETTINGS_MODULE` y `FORTUNA_SECRET_FILE`, además de
`WEEKLY_TRADING_CLOSE` para el cierre. Verifica que el entorno sea efectivo
desde esa identidad y utiliza el archivo privado para credenciales.

| Módulo | Disparador y recuperación propuestos |
| --- | --- |
| `run_every_30_minutes` | Cada 30 minutos. Si falla la última lectura tras el corte, recuperarla antes de intentar emitir la gestión. |
| `run_2_times_a_day` | Dos horas diarias a confirmar por el operador. Ante un código 1, reintentar de forma acotada y revisar las incidencias persistentes. |
| `run_friday` | Activar después del corte confirmado y de la sincronización final. Permitir reintentos acotados antes del domingo a las 19:00 de Honduras. |

Configura la política **No iniciar una nueva instancia** (`IgnoreNew`) por
tarea y una sola definición activa de cada tarea. Los bloqueos PostgreSQL
por titular y cuenta protegen las escrituras y acciones remotas entre
procesos. Verifica la zona efectiva y evita que el inicio tras una
interrupción ejecute el cierre fuera del período que se quiere conciliar.
Recoge stdout y stderr, alerta sobre código 1 y revisa código 2 como
configuración rechazada. Un 0 antes del corte indica que la emisión aún no
correspondía. Valida el resultado del período con la gestión y su punto de
sincronización. [Política de instancias](https://learn.microsoft.com/en-us/windows/win32/taskschd/taskschedulerschema-multipleinstancespolicy-settingstype-element)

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

El entorno de pruebas usa correo en memoria, respuestas de proveedores simuladas y bloqueo de red. El correo de recuperación se envía de forma síncrona, por lo que persiste una posible diferencia de tiempos en producción pese a la respuesta HTTP uniforme. La conciliación tras un fallo entre MetaApi y el commit local, la entrega real de correo en producción y la compatibilidad del terminal quedan pendientes de verificación operativa.

## Reembolsos PayPal

El superusuario abre el intento de pago acreditado desde su comprobante y elige **Gestionar reembolsos**. Indica importe en USD y motivo, confirma y verifica el resultado. El límite es el importe original menos los reembolsos confirmados; no se repite una solicitud pendiente o incierta. Si la devolución se realizó directamente en PayPal, usa su ID para conciliarla. Se conserva el comprobante original y se avisa al cliente y administrador. Una devolución parcial conserva el acceso; la total termina únicamente el período devuelto, sin cancelar períodos posteriores pagados. Si corresponde desconectar el VPS, el trabajo de suspensión existente reintenta las desconexiones pendientes. La baja ordinaria no devuelve dinero automáticamente. Las comisiones de gestión no revierten operaciones ni fondos del bróker.
