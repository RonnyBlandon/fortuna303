async function processPaymentReturn(form) {
    const status = document.getElementById('payment-outcome');
    const progress = document.getElementById('payment-progress');
    const delays = [0, 750, 1500];
    const pending = form.dataset.pendingMessage;
    const controller = new AbortController();
    const deadline = performance.now() + Number(form.dataset.waitMs);
    let lastMessage = pending;

    function stop() {
        controller.abort();
        status.textContent = lastMessage;
        progress.hidden = true;
    }

    const timer = window.setTimeout(() => {
        if (lastMessage === pending) {
            lastMessage = `Se agotó el tiempo de espera. ${pending}`;
        }
        stop();
    }, Number(form.dataset.waitMs));
    window.addEventListener('pagehide', stop, {once: true});
    status.textContent = form.dataset.processingMessage;
    progress.hidden = false;
    try {
        for (const delay of delays) {
            if (performance.now() + delay >= deadline) {
                break;
            }
            if (delay) {
                await new Promise((resolve) => window.setTimeout(resolve, delay));
            }
            if (controller.signal.aborted || performance.now() >= deadline) {
                break;
            }
            let result;
            try {
                const response = await fetch(form.action, {
                    method: 'POST',
                    mode: 'same-origin',
                    credentials: 'same-origin',
                    headers: {Accept: 'application/json'},
                    body: new FormData(form),
                    signal: controller.signal,
                });
                if (response.redirected || !response.ok) {
                    const error = response.redirected ? 'Inicia sesión para consultar el pago.'
                        : response.status >= 500 ? 'Ocurrió un error interno al procesar el pago.'
                        : 'No se pudo validar el pago.';
                    lastMessage = `${error} La comprobación automática terminó.`;
                    break;
                }
                result = await response.json();
            } catch {
                if (controller.signal.aborted) {
                    break;
                }
                lastMessage = 'Error de comunicación al consultar el pago. Comprueba el estado más tarde antes de intentar otro pago.';
                status.textContent = lastMessage;
                break;
            }
            if (controller.signal.aborted || performance.now() >= deadline) {
                break;
            }
            lastMessage = result.message;
            if (result.url) {
                window.location.replace(result.url);
                return;
            }
            status.textContent = lastMessage;
            if (!result.retry) {
                break;
            }
        }
    } finally {
        window.clearTimeout(timer);
        window.removeEventListener('pagehide', stop);
        stop();
    }
}

const paymentReturn = document.getElementById('payment-reconciliation');
if (paymentReturn) {
    processPaymentReturn(paymentReturn);
}
