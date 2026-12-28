"""Browser credentials, external authentication deadlines and verified logout notices."""
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user_model, login
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from .identity_contract import IdentitySource, SsoRejected, VerifiedLogout, check_registration
from .models import (
    BrowserLoginSession, ExternalIdentity, IdentityAuditEvent, IdentityProviderRegistration, SsoAuthorizationAttempt,
    UpstreamLogoutWindow,
)
from .persistent_sessions import RESUME_WINDOW
from .sso_config import provider_for


AUTHORIZATION_LIFETIME = timedelta(minutes=10)
DEFAULT_EXTERNAL_LIFETIME = timedelta(days=7)


def device_name(agent):
    # Store only known product names. A raw user agent can contain identifying data.
    browser = next((label for token, label in (
        ("Edg/", "Edge"), ("Firefox/", "Firefox"), ("FxiOS/", "Firefox"), ("Chrome/", "Chrome"),
        ("CriOS/", "Chrome"), ("Safari/", "Safari"),
    ) if token in agent), "")
    platform = next((label for token, label in (
        ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
        ("Macintosh", "macOS"), ("Linux", "Linux"),
    ) if token in agent), "")
    return " · ".join(filter(None, (browser, platform)))


def digest(namespace, value):
    return salted_hmac("workspace." + namespace, value, algorithm="sha256").hexdigest()


def absolute_deadline(provider, authenticated_at, *limits):
    lifetime = (timedelta(seconds=provider.session_lifetime_seconds) if provider.session_lifetime_seconds
                else DEFAULT_EXTERNAL_LIFETIME)
    return min([authenticated_at + lifetime, *(value for value in limits if value is not None)])


def registered_source(row, identity):
    if not identity or row.user_id != identity.user_id or identity.pk != row.external_identity_id:
        raise SsoRejected("sso_state_invalid")
    provider = provider_for(identity.provider_id).source
    check_registration(IdentityProviderRegistration.objects.filter(pk=provider.provider_id).first(), provider)
    if provider.fingerprint != identity.provider_fingerprint:
        raise SsoRejected("sso_provider_changed", 403)
    return provider


def external_source(row, identity):
    provider = registered_source(row, identity)
    now = timezone.now()
    if (not row.authenticated_at or row.authenticated_at > now or not row.expire_date or not row.absolute_expires_at
            or row.expire_date <= now):
        raise SsoRejected("sso_session_expired", 401)
    # A lower configured limit takes effect now. Raising it never loosens the original grant.
    deadline = absolute_deadline(provider, row.authenticated_at, row.absolute_expires_at, row.expire_date)
    if deadline <= now:
        raise SsoRejected("sso_session_expired", 401)
    if deadline < row.expire_date:
        # The update can only shorten an active record, including during a concurrent logout.
        BrowserLoginSession.objects.filter(pk=row.pk, expire_date__gt=deadline).update(
            expire_date=deadline, absolute_expires_at=deadline)
        row.expire_date = row.absolute_expires_at = deadline
    return provider


@transaction.atomic
def establish_login(request, user, *, identity=None, provider=None, principal=None):
    # Serialize issuance against administrator revocation and inactive accounts.
    current = get_user_model().objects.select_for_update().filter(pk=user.pk, is_active=True).first()
    if not current or not constant_time_compare(current.get_session_auth_hash(), user.get_session_auth_hash()):
        raise SsoRejected("sso_account_unavailable", 403)
    now = timezone.now()
    values = {"authenticated_at": now, "last_seen_at": now,
              "device_name": device_name(request.headers.get("User-Agent", ""))}
    if identity:
        authenticated = principal.authenticated_at or now
        deadline = absolute_deadline(provider, authenticated, principal.expires_at, principal.eligible_until)
        if authenticated > now or deadline <= now:
            raise SsoRejected("sso_session_expired", 401)
        values.update(external_identity_id=identity.pk, authenticated_at=authenticated,
                      expire_date=deadline, absolute_expires_at=deadline)
        if principal.upstream_session_id:
            values["upstream_session_digest"] = digest("upstream-session", principal.upstream_session_id)
    login(request, current, backend=settings.AUTHENTICATION_BACKENDS[0])
    if not identity:
        values["expire_date"] = request.session.local_deadline(now)
    request.session.save()
    rows = BrowserLoginSession.objects.filter(pk=request.session.session_key, user_id=current.pk)
    if not rows.update(**values):
        raise SsoRejected("sso_state_invalid")
    if identity:
        request.session["externalIdentityId"] = identity.pk
        request.session.save()


def active_logins(request):
    now = timezone.now()
    rows = BrowserLoginSession.objects.filter(
        expire_date__gt=now, user_id=request.user.pk,
    ).order_by(F("last_seen_at").desc(nulls_last=True), F("authenticated_at").desc(nulls_last=True), "login_id")
    identities = {i.pk: i for i in request.user.external_identities.all()}
    auth_hash = request.user.get_session_auth_hash()
    for row in rows:
        data = request.session.decode(row.session_data)
        if (data.get(SESSION_KEY) != str(request.user.pk)
                or not constant_time_compare(data.get(HASH_SESSION_KEY, ""), auth_hash)
                or data.get("externalIdentityId", "") != row.external_identity_id):
            continue
        provider = None
        if row.external_identity_id:
            try:
                provider = external_source(row, identities.get(row.external_identity_id))
            except SsoRejected:
                continue
        yield row, provider


def audit_login(action, row, actor_id):
    IdentityAuditEvent.objects.create(
        action=action, outcome="success", actor_id=actor_id, user_id=row.user_id,
        identity_id=row.external_identity_id, resource_type="login_session", resource_id=str(row.login_id),
    )


def audit_logout(request):
    row = BrowserLoginSession.objects.select_for_update().filter(
        pk=request.COOKIES.get(settings.SESSION_COOKIE_NAME)).first()
    if row and row.user_id:
        audit_login("logout", row, request.user.pk)
        if not request.user.is_authenticated:
            row.delete()


def expired_login(request, *, consume_for=None):
    """Look up an expired credential only to select the original upstream sign-in."""
    key = request.COOKIES.get(settings.SESSION_COOKIE_NAME)
    if not key or request.user.is_authenticated:
        return None
    now = timezone.now()
    rows = BrowserLoginSession.objects.filter(
        pk=key, expire_date__gt=now - RESUME_WINDOW, expire_date__lte=now, authenticated_at__isnull=False,
        absolute_expires_at__isnull=False,
    ).exclude(external_identity_id="")
    if consume_for:
        owner = rows.values_list("user_id", flat=True).first()
        if not owner:
            return None
        # Match the lock order used by revocation. Hold the account until the attempt exists.
        if not get_user_model().objects.select_for_update().filter(pk=owner, is_active=True).exists():
            return None
        rows = rows.select_for_update()
    row = rows.first()
    if not row:
        return None
    identity = ExternalIdentity.objects.select_related("user").filter(
        pk=row.external_identity_id, user_id=row.user_id, user__is_active=True).first()
    try:
        registered_source(row, identity)
    except SsoRejected:
        return None
    data = request.session.decode(row.session_data)
    if (data.get(SESSION_KEY) != str(row.user_id)
            or data.get("externalIdentityId") != identity.pk
            or not constant_time_compare(data.get(HASH_SESSION_KEY, ""), identity.user.get_session_auth_hash())):
        return None
    if consume_for:
        if identity.provider_id != consume_for:
            return None
        row.delete()
    return identity, row.upstream_session_digest


def revoke_user_sessions(user_id, *, using=None):
    BrowserLoginSession.objects.using(using).filter(user_id=user_id).delete()
    SsoAuthorizationAttempt.objects.using(using).filter(actor_id=user_id).update(expires_at=timezone.now())


def revoke_disabled_account(instance, using, raw, created, **kwargs):
    if not raw and not created and not instance.is_active:
        with transaction.atomic(using=using):
            revoke_user_sessions(instance.pk, using=using)


@transaction.atomic
def revoke_provider_sessions(provider_id, *, actor_id):
    provider = IdentityProviderRegistration.objects.select_for_update().get(pk=provider_id)
    identities = ExternalIdentity.objects.filter(provider_id=provider.pk).values("pk")
    count, _ = BrowserLoginSession.objects.filter(external_identity_id__in=identities).delete()
    SsoAuthorizationAttempt.objects.filter(provider_id=provider.pk).update(expires_at=timezone.now())
    IdentityAuditEvent.objects.create(action="provider_logout", outcome="success", actor_id=actor_id,
                                     provider_id=provider.pk, resource_type="identity_provider", resource_id=provider.pk)
    return count


def check_logout_window(principal, attempt):
    # The provider lock serializes this check with incoming logout notices.
    if UpstreamLogoutWindow.objects.filter(
        provider_id=attempt.provider_id, received_at__gte=attempt.started_at,
        subject_digest__in=["", digest("logout-subject", principal.subject)],
        session_digest__in=["", digest("upstream-session", principal.upstream_session_id or "")],
    ).exists():
        raise SsoRejected("sso_state_invalid")


@transaction.atomic
def apply_verified_logout(provider: IdentitySource, notice: VerifiedLogout):
    """The protocol adapter verifies the issuer and signature before calling this hook."""
    registration = IdentityProviderRegistration.objects.select_for_update().filter(pk=provider.provider_id).first()
    check_registration(registration, provider)
    if provider_for(provider.provider_id).revision != provider.revision:
        raise SsoRejected("sso_provider_changed", 403)
    if (notice.provider_id != provider.provider_id or not notice.notification_id
            or not (notice.subject or notice.upstream_session_id)):
        raise SsoRejected("sso_logout_invalid")
    receipt = digest("logout-notice", notice.notification_id)
    # The provider lock also serializes duplicate receipts and new logins.
    _, first = IdentityAuditEvent.objects.get_or_create(
        action="upstream_notification", outcome="success", provider_id=provider.provider_id,
        resource_type="logout_notification", resource_id=receipt, defaults={"revision": provider.revision},
    )
    if not first:
        return 0
    # On a first login there may be no identity or browser session to revoke yet.
    UpstreamLogoutWindow.objects.filter(received_at__lt=timezone.now() - AUTHORIZATION_LIFETIME).delete()
    UpstreamLogoutWindow.objects.create(
        provider_id=provider.provider_id,
        subject_digest=digest("logout-subject", notice.subject) if notice.subject else "",
        session_digest=digest("upstream-session", notice.upstream_session_id) if notice.upstream_session_id else "",
    )
    identities = ExternalIdentity.objects.filter(provider_id=provider.provider_id,
                                                 provider_fingerprint=provider.fingerprint)
    if notice.subject:
        identities = identities.filter(subject=notice.subject)
    sessions = BrowserLoginSession.objects.filter(external_identity_id__in=identities.values("pk"))
    # A resume exchanges the expired browser record for an actor-bound attempt.
    # Expire matching attempts too, including a callback waiting on its upstream exchange.
    attempts = SsoAuthorizationAttempt.objects.filter(
        provider_id=provider.provider_id, purpose="login", actor_id__in=identities.values("user_id"),
    )
    if notice.upstream_session_id:
        sid_digest = digest("upstream-session", notice.upstream_session_id)
        sessions = sessions.filter(upstream_session_digest=sid_digest)
        attempts = attempts.filter(resume_upstream_digest=sid_digest)
    attempts.update(expires_at=timezone.now())
    count, _ = sessions.delete()
    return count
