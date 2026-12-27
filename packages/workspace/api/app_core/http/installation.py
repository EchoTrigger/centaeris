from django.conf import settings
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.http import JsonResponse
from django.utils.cache import add_never_cache_headers
from ninja import Router, Status
from pydantic import Field

from app_core.installation import check_empty, installation_state, submit

from .schema import ErrorResponse, StrictSchema
from .security import require_public_csrf


router = Router(tags=["installation"], by_alias=True)
PUBLIC_PATHS = {"/health", "/api/csrf", "/api/install/status", "/api/install"}


def _installation_error(request, status, code):
    if request.path_info == "/api/scim/v2" or request.path_info.startswith("/api/scim/v2/"):
        from .scim import unavailable
        return unavailable(status)
    return JsonResponse({"error": code}, status=status, headers={"Cache-Control": "no-store"})


class InstallationMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.install_pending = False
        if settings.INSTALL_MODE == "web":
            request.get_host()
            try:
                request.install_pending = installation_state().status == "pending"
                if request.install_pending and request.path_info not in PUBLIC_PATHS:
                    return _installation_error(request, 403, "installation_required")
            except (DatabaseError, CommandError):
                return _installation_error(request, 503, "installation_unavailable")
        response = self.get_response(request)
        if request.path_info in PUBLIC_PATHS:
            add_never_cache_headers(response)
        return response


class InstallationResponse(StrictSchema):
    pending: bool


class InstallationError(ErrorResponse):
    issues: list[str] = Field(default_factory=list)


class InstallationRequest(StrictSchema):
    email: str = Field(min_length=1, max_length=150)
    password: str = Field(min_length=1, max_length=1024)


@router.get("/install/status", auth=None, response={200: InstallationResponse, 503: ErrorResponse})
def install_status(request):
    if request.install_pending:
        try:
            check_empty()
        except (DatabaseError, CommandError):
            return Status(503, {"error": "installation_unavailable"})
    return {"pending": request.install_pending}


@router.post(
    "/install",
    auth=require_public_csrf,
    response={200: InstallationResponse, 400: InstallationError, 403: ErrorResponse,
              409: ErrorResponse, 429: ErrorResponse, 503: ErrorResponse},
)
def install_workspace(request, payload: InstallationRequest):
    if settings.INSTALL_MODE != "web":
        return Status(409, {"error": "installation_complete"})
    if request.headers.get("Origin") != settings.WEB_ORIGIN:
        return Status(403, {"error": "csrf_failed"})
    if any("\x00" in value for value in (payload.email, payload.password)):
        return Status(400, {"error": "installation_invalid"})
    try:
        status, body = submit(payload)
    except (DatabaseError, CommandError):
        return Status(503, {"error": "installation_unavailable"})
    return Status(status, body)
