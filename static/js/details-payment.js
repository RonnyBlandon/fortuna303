const pendingForms = document.querySelectorAll('form[data-pending-text]');

for (const form of pendingForms) {
    const button = form.querySelector('button[type="submit"]');
    const initialText = button.textContent;
    const initiallyDisabled = button.disabled;

    form.addEventListener('submit', (event) => {
        if (button.disabled) {
            event.preventDefault();
            return;
        }
        button.disabled = true;
        button.textContent = form.dataset.pendingText;
        form.setAttribute('aria-busy', 'true');
    });

    window.addEventListener('pageshow', () => {
        button.disabled = initiallyDisabled;
        button.textContent = initialText;
        form.removeAttribute('aria-busy');
    });
}
