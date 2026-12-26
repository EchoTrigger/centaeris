"""Django's database session backend with explicit, nullable login deadlines."""
from copy import deepcopy
import logging

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.middleware import SessionMiddleware
from django.contrib.sessions.backends.base import UpdateError
from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore
from django.core.exceptions import SuspiciousOperation
from django.db import router, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.cache import add_never_cache_headers, patch_vary_headers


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
        return super().process_response(request, response)


class SessionStore(DatabaseSessionStore):
    @classmethod
    def get_model_class(cls):
        from .models import BrowserLoginSession
        return BrowserLoginSession

    def _get_session_from_db(self):
        try:
            instance = self.model.objects.filter(
                Q(expire_date__isnull=True) | Q(expire_date__gt=timezone.now()),
                session_key=self.session_key,
            ).get()
            self._loaded_permanent = instance.expire_date is None
            self._loaded_external_id = instance.external_identity_id
            self._loaded_expiry = instance.expire_date
            return instance
        except (self.model.DoesNotExist, SuspiciousOperation) as error:
            if isinstance(error, SuspiciousOperation):
                logging.getLogger("django.security.%s" % error.__class__.__name__).warning(str(error))
            self._loaded_permanent = False
            self._session_key = None

    def load(self):
        data = super().load()
        if getattr(self, "_loaded_external_id", "") and data:
            # Never downgrade a partially written or mismatched external login to a password login.
            if data.get("externalIdentityId") != self._loaded_external_id or self._loaded_expiry is None:
                self._session_key = None
                return {}
        self._loaded_data = deepcopy(data)
        return data

    async def aload(self):
        return await sync_to_async(self.load, thread_sensitive=True)()

    def expired_during_request(self):
        # A view may already have committed before Django renews an unchanged cookie.
        # Keep that response intact and leave the expired credential for the next 401.
        return (getattr(self, "_loaded_external_id", "") and self._loaded_expiry is not None
                and self._loaded_expiry <= timezone.now() and self._loaded_data == self._session)

    def save(self, must_create=False):
        data = self._get_session(no_load=must_create)
        if must_create or self.session_key is None or SESSION_KEY not in data:
            return super().save(must_create=must_create)

        # Middleware saves the cookie on every request. Update only Django's payload,
        # leaving revocation, external deadlines and one-time proofs under row locks.
        using = router.db_for_write(self.model)
        rows = self.model.objects.using(using).filter(pk=self.session_key)
        if data.get("externalIdentityId"):
            rows = rows.filter(external_identity_id=data["externalIdentityId"],
                               user_id=data[SESSION_KEY], expire_date__gt=timezone.now())
            changes = {}
        else:
            rows = rows.filter(external_identity_id="")
            changes = {"user_id": data[SESSION_KEY],
                       "expire_date": self.get_expiry_date() if "_session_expiry" in data else None}
        unchanged = data == getattr(self, "_loaded_data", None)
        if unchanged and (data.get("externalIdentityId") or
                          (self._loaded_permanent and "_session_expiry" not in data)):
            if not rows.exists():
                raise UpdateError
        elif not rows.update(session_data=self.encode(data), **changes):
            raise UpdateError

    async def asave(self, must_create=False):
        return await sync_to_async(self.save, thread_sensitive=True)(must_create=must_create)

    def create_model_instance(self, data):
        instance = super().create_model_instance(data)
        if SESSION_KEY in data:
            instance.user_id = data[SESSION_KEY]
            if "_session_expiry" not in data:
                instance.expire_date = None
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
                "login_id", "device_name", "authenticated_at", "expire_date", "external_identity_id",
                "absolute_expires_at", "upstream_session_digest", "reauthenticated_at",
            ).first()
            if not previous or (previous["expire_date"] and previous["expire_date"] <= timezone.now()):
                raise UpdateError
            super().cycle_key()
            rows.filter(pk=self.session_key).update(**previous)

    async def acycle_key(self):
        return await sync_to_async(self.cycle_key, thread_sensitive=True)()
