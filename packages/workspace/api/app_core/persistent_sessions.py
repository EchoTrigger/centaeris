"""Django's database session backend with sliding local and fixed external login deadlines."""
from copy import deepcopy
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.middleware import SessionMiddleware
from django.contrib.sessions.backends.base import UpdateError
from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore
from django.db import router, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.cache import add_never_cache_headers, patch_vary_headers


RESUME_WINDOW = timedelta(days=30)
ACTIVITY_INTERVAL = timedelta(minutes=1)


class BrowserSessionMiddleware(SessionMiddleware):
    def process_response(self, request, response):
        if request.path_info in {"/api/me", "/api/logout"} or request.path_info.startswith((
            "/api/account/login-sessions", "/api/sso/", "/api/admin/identity-providers",
        )):
            add_never_cache_headers(response)
        if hasattr(request, "session") and not request.session.modified and settings.SESSION_COOKIE_NAME in request.COOKIES:
            # A late 401 must neither replace the new authorization cookie nor discard
            # the expired key before the CSRF-protected sign-in request consumes it.
            request.session.get(SESSION_KEY)
            if request.session.session_key is None or (
                isinstance(request.session, SessionStore) and request.session.expired_during_request()
            ):
                patch_vary_headers(response, ("Cookie",))
                return response
        if response.status_code >= 400 and hasattr(request, "session"):
            request.session.authenticated_activity = False
        return super().process_response(request, response)


class SessionStore(DatabaseSessionStore):
    @classmethod
    def get_model_class(cls):
        from .models import BrowserLoginSession
        return BrowserLoginSession

    @classmethod
    def clear_expired(cls):
        # Natural SSO expiry leaves a short window to route the next sign-in.
        now = timezone.now()
        cls.get_model_class().objects.filter(
            Q(external_identity_id="", expire_date__lte=now) | Q(expire_date__lte=now - RESUME_WINDOW)
        ).delete()

    @classmethod
    async def aclear_expired(cls):
        await sync_to_async(cls.clear_expired)()

    def _get_session_from_db(self):
        instance = super()._get_session_from_db()
        if instance is not None:
            self._loaded_external_id = instance.external_identity_id
            self._loaded_expiry = instance.expire_date
            self._last_seen = instance.last_seen_at
        return instance

    def load(self):
        data = super().load()
        if getattr(self, "_loaded_external_id", "") and data:
            # Never downgrade a partially written or mismatched external login to a password login.
            if data.get("externalIdentityId") != self._loaded_external_id or self._loaded_expiry is None:
                self._session_key = None
                return {}
        self._loaded_key = self.session_key
        self._loaded_data = deepcopy(data)
        return data

    async def aload(self):
        return await sync_to_async(self.load, thread_sensitive=True)()

    def expired_during_request(self):
        # A view may already have committed before Django renews an unchanged cookie.
        # Keep that response intact and leave the expired credential for the next 401.
        return (getattr(self, "_loaded_expiry", None) is not None
                and self._loaded_expiry <= timezone.now() and self._loaded_data == self._session)

    def local_deadline(self, now):
        deadline = now + timedelta(days=settings.LOCAL_LOGIN_IDLE_DAYS)
        if "_session_expiry" in self:
            deadline = min(deadline, self.get_expiry_date(modification=now))
        return deadline

    def save(self, must_create=False):
        data = self._get_session(no_load=must_create)
        if must_create or self.session_key is None or SESSION_KEY not in data:
            return super().save(must_create=must_create)

        now = timezone.now()
        using = router.db_for_write(self.model)
        external = data.get("externalIdentityId", "")
        rows = self.model.objects.using(using).filter(
            pk=self.session_key, external_identity_id=external, expire_date__gt=now,
        )
        if external:
            rows = rows.filter(user_id=data[SESSION_KEY])

        # Public endpoints also run SessionMiddleware. Only an authenticated
        # request or a new login can renew an idle browser.
        previous = getattr(self, "_loaded_data", {})
        new_login = SESSION_KEY not in previous or self.session_key != getattr(self, "_loaded_key", None)
        seen = getattr(self, "_last_seen", None)
        touch = getattr(self, "authenticated_activity", False) and (
            seen is None or now - seen >= ACTIVITY_INTERVAL or "_session_expiry" in data
        )
        changes = {}
        if new_login or data != previous:
            changes["session_data"] = self.encode(data)
        if touch or new_login:
            changes["last_seen_at"] = now
        if not external:
            if new_login:
                changes["user_id"] = data[SESSION_KEY]
            if new_login or touch or data.get("_session_expiry") != previous.get("_session_expiry"):
                changes["expire_date"] = self.local_deadline(now)

        if not changes:
            if not rows.exists():
                raise UpdateError
            return
        # A late heartbeat must not overwrite a concurrent deadline change.
        target = rows
        if not new_login and (touch or "expire_date" in changes):
            target = rows.filter(expire_date=self._loaded_expiry, last_seen_at=seen)
        if not target.update(**changes):
            if "session_data" in changes or not rows.exists():
                raise UpdateError
            return

        # A view may save explicitly before SessionMiddleware saves again.
        if "session_data" in changes:
            self._loaded_data = deepcopy(data)
            self._loaded_key = self.session_key
        if "last_seen_at" in changes:
            self._last_seen = now
        if "expire_date" in changes:
            self._loaded_expiry = changes["expire_date"]

    async def asave(self, must_create=False):
        return await sync_to_async(self.save, thread_sensitive=True)(must_create=must_create)

    def create_model_instance(self, data):
        instance = super().create_model_instance(data)
        if SESSION_KEY in data:
            instance.user_id = data[SESSION_KEY]
            instance.last_seen_at = timezone.now()
            instance.expire_date = self.local_deadline(instance.last_seen_at)
        return instance

    def cycle_key(self):
        # Password changes and Django's signing-key rotation must not turn an
        # already revoked cookie into a new login or lose its external deadline.
        if SESSION_KEY not in self or not self.session_key:
            return super().cycle_key()
        using = router.db_for_write(self.model)
        rows = self.model.objects.using(using)
        with transaction.atomic(using=using):
            previous = rows.select_for_update().filter(pk=self.session_key).values(
                "login_id", "device_name", "authenticated_at", "last_seen_at", "expire_date", "external_identity_id",
                "absolute_expires_at", "upstream_session_digest",
            ).first()
            if not previous or (previous["expire_date"] and previous["expire_date"] <= timezone.now()):
                raise UpdateError
            super().cycle_key()
            rows.filter(pk=self.session_key).update(**previous)

    async def acycle_key(self):
        return await sync_to_async(self.cycle_key, thread_sensitive=True)()
