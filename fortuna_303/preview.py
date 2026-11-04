
from django.http import HttpResponseForbidden


class LocalPreviewMiddleware:
    public_views = {
        "home_app:home",
        "home_app:terms",
        "home_app:privacy_policy",
        "home_app:how_work",
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.headers["Content-Security-Policy"] = (
            "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-src 'none'; "
            "form-action 'none'; object-src 'none'"
        )
        return response

    def process_view(self, request, view, args, kwargs):
        if request.method not in {"GET", "HEAD"} or request.resolver_match.view_name not in self.public_views:
            return HttpResponseForbidden("Vista local de solo lectura. Use las pruebas para flujos de aplicación.")
        return None
