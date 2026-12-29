for (const button of document.querySelectorAll('[data-open-dialog]')) {
    button.addEventListener('click', () => {
        document.getElementById(button.dataset.openDialog).showModal();
    });
}
