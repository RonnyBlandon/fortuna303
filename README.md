# Fortuna303

Plataforma web para gestionar servicios de VPS, Copytrading y planes de suscripción relacionados con trading.

## Funcionalidades

- Registro, activación de cuentas y recuperación de contraseña.
- Catálogo de planes y gestión de suscripciones y renovaciones.
- Pagos con PayPal, webhooks y reembolsos totales y parciales.
- Historial de pagos y comprobantes electrónicos de pago no fiscales.
- Gestión de cuentas MetaTrader 5 e integración con MetaApi.
- Panel de administración y tareas automáticas de mantenimiento.
- Interfaz adaptable a dispositivos móviles.

## Tecnologías

- **Backend:** Python 3.15, Django 6.1.4 y PostgreSQL 18.
- **Frontend:** HTML, CSS y JavaScript.
- **Integraciones:** PayPal, Google reCAPTCHA, SMTP y MetaApi.

## Ejecutar localmente

Con un entorno virtual activo, PostgreSQL configurado con la base `fortuna_local` y el archivo privado `secret.json` preparado:

```bash
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```

Abrir [http://127.0.0.1:8000](http://127.0.0.1:8000). En desarrollo se utiliza PayPal Sandbox sin dinero real y la integración de trading es simulada. Las credenciales privadas nunca se publican en Git.

## Pruebas

```bash
python manage.py test
```

La suite usa una sola base temporal de PostgreSQL, eliminada al terminar.

## Despliegue

Los pagos y reembolsos se han validado en Sandbox. El despliegue real requiere HTTPS y un webhook permanente; la integración de trading real queda pendiente de validación. Consultar la [guía de despliegue en Linux](deploy/linux/README.md).

**Desarrollado por Ronny Blandon.**
