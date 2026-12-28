"""Browser-bound authorization attempts and local session revalidation."""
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
    RevokedLogin, associate_identity, audit_identity, register_provider,
    require_installation, require_login_session,
)
from .identity_contract import SsoRejected, check_namespace, check_registration
from .login_sessions import AUTHORIZATION_LIFETIME, expired_login
from .models import IdentityProviderRegistration, SsoAuthorizationAttempt
from .oauth_adapter import OAuthAdapter
from .provider_management import check_current, require_admin, revision_token
from .saml_bridge import redeem_saml, start_saml
from .sso_config import provider_for


TEST_RETURN = "/settings/identity-providers"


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


def browser_adapter(provider):
    protocol = provider.source.protocol
    if protocol == "oidc":
        from .oidc_adapter import OidcAdapter
        return OidcAdapter(provider)
    if protocol == "cas":
        from .cas_adapter import CasAdapter
        return CasAdapter(provider)
    if protocol == "saml":
        return None  # POST binding uses a separate, sessionless ACS.
    if protocol == "oauth2":
        return OAuthAdapter(provider)
    raise SsoRejected("sso_provider_unavailable", 404)


def begin_authorization(request, provider_id, *, purpose, return_to, current_password="", resume=False,
                        expected_revision=None):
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
        elif purpose == "test":
            actor = request.user
            return_to = TEST_RETURN
        elif actor_id is not None:
            raise SsoRejected("sso_already_authenticated", 409)
        register_provider(source)
        adapter = browser_adapter(provider)
        if source.protocol == "oidc":
            if purpose != "test":
                check_registration(IdentityProviderRegistration.objects.filter(pk=provider_id).first(), source)
            adapter.prepare()
        with transaction.atomic():
            # Serialize every new attempt with provider changes and upstream logout.
            registration = IdentityProviderRegistration.objects.select_for_update().filter(pk=provider_id).first()
            check_current(source)
            if purpose == "test":
                check_namespace(registration, source)
                require_admin(request)
                if expected_revision != revision_token(source.revision, registration):
                    raise SsoRejected("identity_provider_changed", 409)
            else:
                check_registration(registration, source)
            resume_digest = ""
            if resume:
                previous = expired_login(request, consume_for=provider_id)
                if not previous:
                    raise SsoRejected("sso_state_invalid")
                identity, resume_digest = previous
                actor = identity.user
                request.session["resumeIdentityId"] = identity.pk
            now = timezone.now()
            SsoAuthorizationAttempt.objects.filter(expires_at__lt=now).delete()
            binding = session_digest(request)
            if SsoAuthorizationAttempt.objects.filter(session_digest=binding, consumed_at__isnull=True).count() >= 5:
                raise SsoRejected("sso_too_many_attempts", 429)
            state = secrets.token_urlsafe(32)
            attempt = SsoAuthorizationAttempt.objects.create(
                state_digest=hashlib.sha256(state.encode()).hexdigest(), provider_id=provider.provider_id,
                provider_fingerprint=source.fingerprint, provider_revision=source.revision, purpose=purpose,
                actor=actor, actor_auth_hash=actor.get_session_auth_hash() if actor else "", session_digest=binding,
                resume_upstream_digest=resume_digest, return_to=return_to, expires_at=now + AUTHORIZATION_LIFETIME)
            authorization_url = (adapter.authorize(request, state) if adapter is not None
                                 else start_saml(provider, state, attempt))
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
        if attempt.purpose in {"link", "test"}:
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


@transaction.atomic
def check_test_login(request, source, attempt, *, completed=False):
    registration = IdentityProviderRegistration.objects.select_for_update().filter(pk=source.provider_id).first()
    check_namespace(registration, source)
    check_current(source)
    require_admin(request)
    if not SsoAuthorizationAttempt.objects.filter(pk=attempt.pk, expires_at__gt=timezone.now()).exists():
        raise SsoRejected("sso_state_invalid")
    if completed:
        audit_identity("test", provider=source, attempt=attempt)


def complete_authorization(request, provider_id):
    source = attempt = None
    try:
        provider = provider_for(provider_id)
        require_installation()
        source = provider.source
        attempt = consume_attempt(request, provider_id)
        adapter = browser_adapter(provider)
        try:
            if attempt.provider_revision != source.revision or attempt.provider_fingerprint != source.fingerprint:
                raise SsoRejected("sso_provider_changed", 403)
            if attempt.purpose == "test":
                check_test_login(request, source, attempt)
            else:
                check_registration(IdentityProviderRegistration.objects.filter(pk=provider_id).first(), source)
            if attempt.purpose == "link":
                require_login_session(request)
            principal = adapter.verify(request) if adapter is not None else redeem_saml(request, attempt)
        finally:
            if adapter is not None:
                adapter.discard(request)
        if attempt.purpose == "test":
            if principal.provider_id != source.provider_id or provider_for(provider_id).revision != source.revision:
                raise SsoRejected("sso_provider_changed", 403)
            check_test_login(request, source, attempt, completed=True)
            return return_response(TEST_RETURN, ssoNotice="verified")
        pending = associate_identity(request, principal, attempt)
        if pending:
            return return_response("/login", ssoError=pending)
        return return_response(attempt.return_to, **({"ssoNotice": "linked"} if attempt.purpose == "link" else {}))
    except RevokedLogin as error:
        # Save the logout after any failed association transaction has rolled back.
        error.sign_out(request)
        code = "sso_state_invalid"
    except SsoRejected as error:
        code = error.code
    except Exception:
        # Upstream exceptions can carry authorization codes, tokens, URLs or credentials.
        code = "sso_authorization_failed"
    if attempt and attempt.purpose == "login" and request.user.is_authenticated:
        logout(request)
    audit_identity(attempt.purpose if attempt else "callback", provider=source, attempt=attempt, reason=code)
    destination = attempt.return_to if attempt and attempt.purpose in {"link", "test"} else "/login"
    return return_response(destination, ssoError=code)
