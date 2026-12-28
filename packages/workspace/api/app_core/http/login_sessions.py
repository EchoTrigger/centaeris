from uuid import UUID

from django.contrib.auth import get_user_model, logout
from django.db import transaction
from django.utils.crypto import constant_time_compare
from ninja import Router, Status

from app_core.identity import login_session_valid
from app_core.login_sessions import active_logins, audit_login, revoke_user_sessions
from app_core.models import BrowserLoginSession, IdentityAuditEvent
from .schema import ErrorResponse, OkResponse, StrictSchema
from .security import session_auth, superuser_auth


router = Router(tags=["auth"], by_alias=True)
ACCOUNT = "/account/login-sessions"
ERRORS = {400: ErrorResponse, 401: ErrorResponse, 403: ErrorResponse, 503: ErrorResponse}


class LoginSessionResponse(StrictSchema):
    id: str
    is_current: bool
    device_name: str | None
    authenticated_at: str | None
    expires_at: str | None
    absolute_expires_at: str | None
    provider_id: str | None
    provider_name: str | None
    can_logout_upstream: bool


class LoginSessionsResponse(StrictSchema):
    sessions: list[LoginSessionResponse]


class RevokeLoginResponse(StrictSchema):
    ok: bool
    signed_out: bool


class UpstreamLogoutResponse(StrictSchema):
    logout_url: str


class LoginSessionAction(StrictSchema):
    pass


class ConfirmRevocation(StrictSchema):
    confirm: bool


def invalid_request():
    return Status(400, {"error": "login_session_request_invalid"})


@router.get(ACCOUNT, auth=session_auth, response={200: LoginSessionsResponse} | ERRORS)
def list_login_sessions(request):
    if request.GET:
        return invalid_request()
    sessions = []
    for row, provider in active_logins(request):
        current = row.pk == request.session.session_key
        sessions.append({
            "id": str(row.login_id), "isCurrent": current, "deviceName": row.device_name or None,
            "authenticatedAt": row.authenticated_at.isoformat() if row.authenticated_at else None,
            "expiresAt": row.expire_date.isoformat() if row.expire_date else None,
            "absoluteExpiresAt": row.absolute_expires_at.isoformat() if row.absolute_expires_at else None,
            "providerId": provider.provider_id if provider else None,
            "providerName": provider.display_name if provider else None,
            "canLogoutUpstream": bool(current and provider and provider.logout_url),
        })
    if not any(row["isCurrent"] for row in sessions):
        return Status(401, {"error": "authentication_required"})
    return {"sessions": sorted(sessions, key=lambda row: not row["isCurrent"])}


def locked_actor(request, users):
    actor = users.get(request.user.pk)
    return (actor and actor.is_active
            and constant_time_compare(actor.get_session_auth_hash(), request.user.get_session_auth_hash())
            and login_session_valid(request, lock=True))


@router.post(ACCOUNT + "/{sessionId}/revoke", auth=session_auth,
             response={200: RevokeLoginResponse, 404: ErrorResponse} | ERRORS)
@transaction.atomic
def revoke_login_session(request, sessionId: str, payload: LoginSessionAction):
    if request.GET:
        return invalid_request()
    try:
        session_id = UUID(sessionId)
    except ValueError:
        return invalid_request()
    if str(session_id) != sessionId:
        return invalid_request()
    users = get_user_model().objects.select_for_update().in_bulk([request.user.pk])
    if not locked_actor(request, users):
        return Status(401, {"error": "authentication_required"})
    target = BrowserLoginSession.objects.select_for_update().filter(
        user_id=request.user.pk, login_id=session_id).first()
    if target is None:
        return Status(404, {"error": "login_session_not_found"})
    signed_out = target.pk == request.session.session_key
    audit_login("session_revoked", target, request.user.pk)
    if signed_out:
        logout(request)
    else:
        target.delete()
    return {"ok": True, "signedOut": signed_out}


@transaction.atomic
def revoke_all(request, target_id, *, administrator):
    users = get_user_model().objects.select_for_update().order_by("pk").in_bulk([request.user.pk, target_id])
    if not locked_actor(request, users):
        return Status(401, {"error": "authentication_required"})
    if administrator and not users[request.user.pk].is_superuser:
        return Status(403, {"error": "superuser_required"})
    if target_id not in users:
        return Status(404, {"error": "account_not_found"})
    IdentityAuditEvent.objects.create(
        action="admin_sessions_revoked" if administrator else "sessions_revoked", outcome="success",
        actor_id=request.user.pk, user_id=target_id, resource_type="account", resource_id=str(target_id),
    )
    revoke_user_sessions(target_id)
    if target_id == request.user.pk:
        logout(request)
    return {"ok": True}


@router.post(ACCOUNT + "/revoke-all", auth=session_auth, response={200: OkResponse} | ERRORS)
def revoke_all_login_sessions(request, payload: ConfirmRevocation):
    if request.GET or not payload.confirm:
        return invalid_request()
    return revoke_all(request, request.user.pk, administrator=False)


@router.post("/admin/users/{userId}/login-sessions/revoke-all", auth=superuser_auth,
             response={200: OkResponse, 404: ErrorResponse} | ERRORS)
def admin_revoke_login_sessions(request, userId: str, payload: ConfirmRevocation):
    if (request.GET or not payload.confirm or not userId.isascii() or not userId.isdigit()
            or len(userId) > 19 or userId.startswith("0") or int(userId) >= 2**63):
        return invalid_request()
    return revoke_all(request, int(userId), administrator=True)


@router.post(ACCOUNT + "/logout-upstream", auth=session_auth,
             response={200: UpstreamLogoutResponse, 409: ErrorResponse} | ERRORS)
@transaction.atomic
def logout_upstream(request, payload: LoginSessionAction):
    if request.GET:
        return invalid_request()
    if not login_session_valid(request, lock=True):
        return Status(401, {"error": "authentication_required"})
    source = getattr(request, "login_source", None)
    if not source or not source.logout_url:
        return Status(409, {"error": "sso_logout_unavailable"})
    audit_login("upstream_logout", request.browser_login, request.user.pk)
    logout(request)
    return {"logoutUrl": source.logout_url}
