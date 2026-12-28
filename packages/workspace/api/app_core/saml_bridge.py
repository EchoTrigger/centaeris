"""SAML HTTP-POST binding. Only the original browser may redeem the verified result."""

from base64 import urlsafe_b64encode
from datetime import timedelta
import hashlib
from urllib.parse import urlencode

from cryptography.fernet import Fernet
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from pydantic import TypeAdapter

from .identity import audit_identity
from .identity_contract import SsoRejected, VerifiedIdentity
from .models import SamlExchange, SsoAuthorizationAttempt


_principal = TypeAdapter(VerifiedIdentity)
HANDOFF_SECONDS = 60


def _cipher(state):
    # The database has only a digest of this random, single-use browser state.
    key = salted_hmac("sso.saml-exchange", state, algorithm="sha256").digest()
    return Fernet(urlsafe_b64encode(key))


def start_saml(provider, state, attempt):
    from .saml_adapter import SamlAdapter

    url, request_id = SamlAdapter(provider).start(state)
    SamlExchange.objects.filter(expires_at__lte=timezone.now()).delete()
    SamlExchange.objects.create(
        state_digest=attempt.pk, authn_request_id=request_id, expires_at=attempt.expires_at,
    )
    return url


def accept_response(provider, state, response, *, browser=False) -> str:
    """Do not touch a cross-site browser session or confer any authority on this request."""
    from .saml_adapter import SamlAdapter

    if len(state) > 80 or not state.isascii():
        raise SsoRejected("sso_state_invalid")
    key = hashlib.sha256(state.encode()).hexdigest()
    source = provider.source
    attempts = SsoAuthorizationAttempt.objects.filter(
        pk=key, provider_id=provider.provider_id, provider_revision=source.revision,
        provider_fingerprint=source.fingerprint, consumed_at__isnull=True,
    )
    expires_at = attempts.values_list("expires_at", flat=True).first()
    exchange = SamlExchange.objects.filter(pk=key, encrypted_result=None).first()
    if not expires_at or not exchange:
        raise SsoRejected("sso_state_invalid")
    deadline = min(expires_at, exchange.expires_at)
    callback = f"{settings.WEB_ORIGIN}/api/sso/{provider.provider_id}/callback?" + urlencode({"state": state})
    try:
        principal = SamlAdapter(provider).verify_response(response, exchange.authn_request_id)
    except SsoRejected:
        if not browser or deadline <= timezone.now():
            raise
        # Return to the initiating session for normal login, link and trial error handling.
        return callback + "&error=access_denied"
    if deadline <= timezone.now():
        if not browser:
            raise SsoRejected("sso_state_invalid")
        audit_identity("callback", provider=source, reason="sso_state_invalid")
        return settings.WEB_ORIGIN + "/login?ssoError=sso_state_invalid"
    encrypted = _cipher(state).encrypt(_principal.dump_json(principal))
    now = timezone.now()
    pending = attempts.filter(expires_at__gt=now).values("pk")
    updated = SamlExchange.objects.filter(pk__in=pending, encrypted_result=None, expires_at__gt=now).update(
        encrypted_result=encrypted, expires_at=min(deadline, now + timedelta(seconds=HANDOFF_SECONDS)),
    )
    if not updated:
        raise SsoRejected("sso_state_invalid")
    return callback


@transaction.atomic
def redeem_saml(request, attempt):
    if set(request.GET) == {"state", "error"} and request.GET.getlist("error") == ["access_denied"]:
        raise SsoRejected("sso_authorization_failed")
    if set(request.GET) != {"state"}:
        raise SsoRejected("sso_state_invalid")
    exchange = SamlExchange.objects.select_for_update().filter(
        pk=attempt.pk, encrypted_result__isnull=False, expires_at__gt=timezone.now(),
    ).first()
    if not exchange:
        raise SsoRejected("sso_state_invalid")
    principal = _principal.validate_json(_cipher(request.GET["state"]).decrypt(
        bytes(exchange.encrypted_result), ttl=HANDOFF_SECONDS,
    ), strict=True)
    exchange.delete()
    return principal
