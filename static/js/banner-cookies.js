const cookieBanner = document.querySelector('#banner-cookies');
const acceptCookies = document.querySelector('#btn-accept-cookies');

try {
    cookieBanner.hidden = localStorage.getItem('cookies-accepted') === 'true';
} catch {
    cookieBanner.hidden = false;
}

acceptCookies.addEventListener('click', () => {
    cookieBanner.hidden = true;
    try {
        localStorage.setItem('cookies-accepted', 'true');
    } catch {
        // El aviso también se puede cerrar cuando el almacenamiento está bloqueado.
    }
    document.querySelector('#contenido').focus();
});
