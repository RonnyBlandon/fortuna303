const motionPreference = window.matchMedia('(prefers-reduced-motion: reduce)');
const toggle = document.querySelector('.nav-toggle');
const navigation = document.querySelector('#public-navigation');

if (toggle && navigation) {
    document.documentElement.classList.add('nav-enhanced');
    function setNavigation(open) {
        toggle.setAttribute('aria-expanded', String(open));
        navigation.classList.toggle('nav-open', open);
    }
    toggle.addEventListener('click', () => setNavigation(toggle.getAttribute('aria-expanded') !== 'true'));
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && toggle.getAttribute('aria-expanded') === 'true') {
            setNavigation(false);
            toggle.focus();
        }
    });
    navigation.addEventListener('click', event => {
        if (event.target.closest('a')) setNavigation(false);
    });
}

if ('IntersectionObserver' in window && !motionPreference.matches) {
    const observer = new IntersectionObserver(entries => {
        for (const entry of entries) {
            if (entry.isIntersecting) {
                entry.target.classList.replace('reveal-ready', 'reveal-visible');
                observer.unobserve(entry.target);
            }
        }
    }, { threshold: 0.08 });
    for (const section of document.querySelectorAll('[data-reveal]')) {
        section.classList.add('reveal-ready');
        observer.observe(section);
    }
    motionPreference.addEventListener('change', event => {
        if (event.matches) {
            observer.disconnect();
            document.querySelectorAll('.reveal-ready').forEach(section => section.classList.remove('reveal-ready'));
        }
    });
}

for (const disclosure of document.querySelectorAll('details')) {
    disclosure.addEventListener('toggle', () => {
        if (disclosure.open && !motionPreference.matches) {
            for (const content of disclosure.children) {
                if (content.tagName !== 'SUMMARY') content.animate(
                    [{opacity: 0, transform: 'translateY(-6px)'}, {opacity: 1, transform: 'none'}],
                    {duration: 220, easing: 'ease-out'}
                );
            }
        }
    });
}
