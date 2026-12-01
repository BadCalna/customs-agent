from django.http import HttpResponseNotAllowed
from django.middleware.csrf import get_token
from django.shortcuts import render

from apps.ops_admin.events import audit
from apps.ops_admin.pages import _private
from apps.ops_admin.security import explicit_permissions

from .services import PERMISSION


def studio(request):
    if request.method not in {"GET", "HEAD"}:
        return _private(HttpResponseNotAllowed(("GET", "HEAD")))
    get_token(request)
    user = request.user
    if not user.is_authenticated or not user.is_active:
        state, status = "unauthenticated", 401
    elif f"ops_admin.{PERMISSION}" not in explicit_permissions(user):
        state, status = "forbidden", 403
    else:
        audit(request, "engine_studio.opened", target_type="studio.state")
        return _private(render(request, "engine_studio/studio.html"))
    audit(request, "engine_studio.open_denied", target_type="studio.state", outcome="denied", summary_code=state)
    return _private(render(request, "ops_admin/access.html", {"state": state}, status=status))
