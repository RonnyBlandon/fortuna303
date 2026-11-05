const paymentMethods = document.querySelectorAll('#form-payment input[name="payment-method"]');

function highlightPaymentMethod() {
    for (const method of paymentMethods) {
        method.closest('label').classList.toggle('input-radio-checked', method.checked);
    }
}

for (const method of paymentMethods) {
    method.addEventListener('change', highlightPaymentMethod);
}
highlightPaymentMethod();
