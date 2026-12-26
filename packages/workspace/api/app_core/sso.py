"""Browser-bound authorization attempts and local session revalidation."""
from datetime import timedelta
import hashlib
import secrets
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib.auth import get_user_model, logout
from django.db import transaction
from django.http import HttpResponseRedirect
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from .identity import (
    associate_identity, audit_identity, check_registration, register_provider, require_installation,
)
from .identity_contract import SsoRejected
from .models import ExternalIdentity, IdentityProviderRegistration, SsoAuthorizationAttempt
from .oauth_adapter import OAuthAdapter
from .sso_config import validate_providers


AUTHORIZATION_LIFETIME = timedelta(minutes=10)


def providers():
    return validate_providers(getattr(settings, "SSO_PROVIDERS", ()),
        allow_insecure_http=settings.DEBUG and getattr(settings, "SSO_ALLOW_INSECURE_HTTP", False))


def provider_for(provider_id):
    provider = next((p for p in providers() if p.provider_id == provider_id), None)
    if provider is None:
        raise SsoRejected("sso_provider_unavailable", 404)
    return provider


def safe_return_to(value):
    if (not value.startswith("/") or value.startswith("//") or "\\" in value
            or any(ord(c) < 32 for c in value)):
        raise SsoRejected("sso_return_to_invalid")
    return value


def session_digest(request, *, create=True):
    if not request.session.session_key and create:
        request.session.create()
    if not request.session.session_key:
        return ""
    return salted_hmac("sso.browser-session", request.session.session_key, algorithm="sha256").hexdigest()


def begin_authorization(request, provider_id, *, purpose, return_to, current_password=""):
    source = None
    actor_id = request.user.pk if request.user.is_authenticated else None
    try:
        provider = provider_for(provider_id)
        source = provider.source
        require_installation()
        safe_return_to(return_to)
        actor = None
        if purpose == "link":
            actor = get_user_model().objects.filter(pk=actor_id, is_active=True).first()
            if not actor or not actor.check_password(current_password):
                raise SsoRejected("account_current_password_invalid", 403)
        elif actor_id is not None:
            raise SsoRejected("sso_already_authenticated", 409)
        register_provider(source)
        now = timezone.now()
        SsoAuthorizationAttempt.objects.filter(expires_at__lt=now).delete()
        binding = session_digest(request)
        if SsoAuthorizationAttempt.objects.filter(session_digest=binding, consumed_at__isnull=True).count() >= 5:
            raise SsoRejected("sso_too_many_attempts", 429)
        state = secrets.token_urlsafe(32)
        authorization_url = OAuthAdapter(provider).authorize(request, state)
        with transaction.atomic():
            attempt = SsoAuthorizationAttempt.objects.create(
                state_digest=hashlib.sha256(state.encode()).hexdigest(), provider_id=provider.provider_id,
                provider_fingerprint=source.fingerprint, provider_revision=source.revision, purpose=purpose,
                actor=actor, actor_auth_hash=actor.get_session_auth_hash() if actor else "", session_digest=binding,
                return_to=return_to, expires_at=now + AUTHORIZATION_LIFETIME)
            audit_identity(f"{purpose}_started", provider=source, attempt=attempt)
        return {"authorizationUrl": authorization_url}
    except SsoRejected as error:
        audit_identity(f"{purpose}_started", provider=source, actor_id=actor_id, reason=error.code)
        raise


def consume_attempt(request, provider_id):
    states = request.GET.getlist("state")
    if len(states) != 1 or not states[0] or len(states[0]) > 512:
        raise SsoRejected("sso_state_invalid")
    digest = hashlib.sha256(states[0].encode()).hexdigest()
    with transaction.atomic():
        attempt = SsoAuthorizationAttempt.objects.select_for_update().filter(pk=digest).first()
        if (not attempt or attempt.consumed_at or attempt.expires_at <= timezone.now()
                or attempt.provider_id != provider_id
                or not constant_time_compare(attempt.session_digest, session_digest(request, create=False))):
            raise SsoRejected("sso_state_invalid")
        if attempt.purpose == "link":
            if (not request.user.is_authenticated or request.user.pk != attempt.actor_id
                    or not constant_time_compare(request.user.get_session_auth_hash(), attempt.actor_auth_hash)):
                raise SsoRejected("sso_state_invalid")
        elif request.user.is_authenticated:
            raise SsoRejected("sso_state_invalid")
        attempt.consumed_at = timezone.now()
        attempt.save(update_fields=["consumed_at"])
    return attempt


def return_response(path, **message):
    parts = urlsplit(path)
    query = dict(parse_qsl(parts.query))
    query.update(message)
    response = HttpResponseRedirect(settings.WEB_ORIGIN + urlunsplit(("", "", parts.path, urlencode(query), parts.fragment)))
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


def complete_authorization(request, provider_id):
    source = attempt = None
    try:
        provider = provider_for(provider_id)
        require_installation()
        source = provider.source
        attempt = consume_attempt(request, provider_id)
        adapter = OAuthAdapter(provider)
        try:
            check_registration(IdentityProviderRegistration.objects.filter(pk=provider_id).first(), source)
            if attempt.provider_revision != source.revision or attempt.provider_fingerprint != source.fingerprint:
                raise SsoRejected("sso_provider_changed", 403)
            principal = adapter.verify(request)
        finally:
            adapter.discard(request)
        associate_identity(request, principal, attempt, provider_for(provider_id).source)
        return return_response(attempt.return_to, **({"ssoNotice": "linked"} if attempt.purpose == "link" else {}))
    except SsoRejected as error:
        code = error.code
    except Exception:
        # Upstream exceptions can carry authorization codes, tokens, URLs or credentials.
        code = "sso_authorization_failed"
    if attempt and attempt.purpose == "login" and request.user.is_authenticated:
        logout(request)
    audit_identity(attempt.purpose if attempt else "callback", provider=source, attempt=attempt, reason=code)
    destination = attempt.return_to if attempt and attempt.purpose == "link" else "/login"
    return return_response(destination, ssoError=code)


def external_session_valid(request):
    identity_id = request.session.get("externalIdentityId")
    if not identity_id:
        return True
    identity = ExternalIdentity.objects.filter(pk=identity_id, user_id=request.user.pk).first()
    if identity:
        try:
            provider = provider_for(identity.provider_id).source
            check_registration(IdentityProviderRegistration.objects.filter(pk=provider.provider_id).first(), provider)
            if provider.fingerprint != identity.provider_fingerprint:
                raise SsoRejected("sso_provider_changed", 403)
            return True
        except SsoRejected as error:
            audit_identity("session", identity=identity, reason=error.code)
    logout(request)
    return False
