"""Active browser sessions renew without changing explicit revocation behavior."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.contrib.auth import SESSION_KEY, get_user_model
from django.contrib.sessions.models import Session as LegacySession
from django.core.management import call_command
from django.conf import settings
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext, override_settings


class PersistentLoginTests(TestCase):
    started_at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="persistent-login@example.test")
        self.browser = Client()
        with patch("django.utils.timezone.now", return_value=self.started_at):
            self.browser.force_login(self.user)
        self.session_key = self.browser.session.session_key

    def request_at(self, elapsed):
        with patch("django.utils.timezone.now", return_value=self.started_at + elapsed):
            return self.browser.get("/api/me")

    def login_model(self):
        from importlib import import_module
        return import_module(settings.SESSION_ENGINE).SessionStore.get_model_class()

    def test_authenticated_requests_renew_the_idle_deadline_and_browser_cookie(self):
        response = self.request_at(timedelta(hours=7))
        self.assertEqual(response.status_code, 200)
        row = self.login_model().objects.get(session_key=self.session_key)
        self.assertEqual(row.last_seen_at, self.started_at + timedelta(hours=7))
        self.assertEqual(row.expire_date, row.last_seen_at + timedelta(days=30))
        cookie = response.cookies["sessionid"]
        self.assertTrue(cookie["expires"])
        self.assertGreater(int(cookie["max-age"]), 8 * 60 * 60)
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")

    def test_continued_use_crosses_original_eight_hour_boundary(self):
        self.assertEqual(self.request_at(timedelta(hours=7)).status_code, 200)
        self.assertEqual(self.request_at(timedelta(hours=9)).status_code, 200)
        self.assertEqual(self.request_at(timedelta(days=29)).status_code, 200)
        self.assertEqual(self.request_at(timedelta(days=40)).status_code, 200)

    def test_other_logins_are_ordered_by_activity_and_unknown_legacy_rows_come_last(self):
        second, third, legacy = Client(), Client(), Client()
        for client, day in [(second, 1), (third, 2), (legacy, 3)]:
            with patch("django.utils.timezone.now", return_value=self.started_at + timedelta(days=day)):
                client.force_login(self.user)
        rows = self.login_model().objects
        rows.filter(pk=legacy.session.session_key).update(last_seen_at=None)
        with patch("django.utils.timezone.now", return_value=self.started_at + timedelta(days=4)):
            self.assertEqual(second.get("/api/me").status_code, 200)
            listing = self.browser.get("/api/account/login-sessions")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual([item["id"] for item in listing.json()["sessions"]],
                         [str(rows.get(pk=client.session.session_key).login_id)
                          for client in (self.browser, second, third, legacy)])

    def test_local_logins_in_independent_browsers_do_not_replace_each_other(self):
        password = "Independent-browser-test-passphrase!2026"
        self.user.set_password(password)
        self.user.save(update_fields=["password"])
        first = Client(enforce_csrf_checks=True)
        second = Client(enforce_csrf_checks=True)
        for browser in [first, second]:
            token = browser.get("/api/csrf").json()["csrfToken"]
            result = browser.post("/api/login", {"email": self.user.username, "password": password},
                content_type="application/json", HTTP_X_CSRFTOKEN=token)
            self.assertEqual(result.status_code, 200)
        self.assertNotEqual(first.session.session_key, second.session.session_key)
        for browser in [first, second]:
            self.assertEqual(browser.get("/api/me").json()["user"]["id"], str(self.user.pk))
        token = second.get("/api/csrf").json()["csrfToken"]
        self.assertEqual(second.post("/api/logout", {}, content_type="application/json", HTTP_X_CSRFTOKEN=token).status_code, 200)
        self.assertEqual(second.get("/api/me").status_code, 401)
        self.assertEqual(first.get("/api/me").status_code, 200)

    def test_expiry_is_enforced_before_collection(self):
        self.assertEqual(self.request_at(timedelta(days=30)).status_code, 401)
        self.assertEqual(self.request_at(timedelta(days=3650)).status_code, 401)
        self.assertTrue(self.login_model().objects.filter(pk=self.session_key).exists())
        with patch("django.utils.timezone.now", return_value=self.started_at + timedelta(days=30)):
            call_command("clearsessions")
        self.assertFalse(self.login_model().objects.filter(pk=self.session_key).exists())

    @override_settings(LOCAL_LOGIN_IDLE_DAYS=2)
    def test_configured_idle_period_slides_on_successful_authenticated_activity(self):
        self.assertEqual(self.request_at(timedelta(days=1)).status_code, 200)
        self.assertEqual(self.request_at(timedelta(days=2)).status_code, 200)
        self.assertEqual(self.request_at(timedelta(days=4)).status_code, 401)

    def test_public_or_failed_requests_do_not_renew_logins(self):
        with patch("django.utils.timezone.now", return_value=self.started_at + timedelta(days=29)):
            self.assertEqual(self.browser.get("/api/csrf").status_code, 200)
            self.assertEqual(self.browser.get("/api/account/login-sessions?userId=1").status_code, 400)
        self.assertEqual(self.request_at(timedelta(days=30)).status_code, 401)

    def test_late_renewal_cannot_move_a_newer_deadline(self):
        from .persistent_sessions import SessionStore
        older = SessionStore(self.session_key)
        older.authenticated_activity = True
        with patch("django.utils.timezone.now", return_value=self.started_at + timedelta(days=1)):
            self.assertEqual(older[SESSION_KEY], str(self.user.pk))
        self.assertEqual(self.request_at(timedelta(days=3)).status_code, 200)
        with patch("django.utils.timezone.now", return_value=self.started_at + timedelta(days=2)):
            older.save()
        self.assertEqual(self.login_model().objects.get(pk=self.session_key).expire_date,
                         self.started_at + timedelta(days=33))

    def test_unchanged_authenticated_get_renews_cookie_without_writing_server_records(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.request_at(timedelta(seconds=30))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.cookies["sessionid"]["expires"])
        self.assertFalse(any(query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                             for query in queries))

    def test_revoking_the_stored_credential_rejects_the_same_browser_cookie(self):
        self.login_model().objects.filter(session_key=self.session_key).delete()
        self.assertEqual(self.request_at(timedelta(hours=1)).status_code, 401)

    def test_explicit_logout_invalidates_the_persistent_session(self):
        self.assertEqual(self.request_at(timedelta(hours=7)).status_code, 200)
        with patch("django.utils.timezone.now", return_value=self.started_at + timedelta(hours=7)):
            csrf = self.browser.get("/api/csrf").json()["csrfToken"]
            response = self.browser.post("/api/logout", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.request_at(timedelta(hours=9)).status_code, 401)

    def test_disabled_account_cannot_renew_the_session(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertEqual(self.request_at(timedelta(hours=7)).status_code, 401)

    def test_password_change_invalidates_the_original_login_credential(self):
        self.user.set_password("new-credential-for-test")
        self.user.save(update_fields=["password"])
        self.assertEqual(self.request_at(timedelta(hours=1)).status_code, 401)

    def legacy_browser(self):
        browser = Client()
        with override_settings(SESSION_COOKIE_AGE=8 * 60 * 60, SESSION_EXPIRE_AT_BROWSER_CLOSE=True,
                               SESSION_SAVE_EVERY_REQUEST=False, SESSION_ENGINE="django.contrib.sessions.backends.db"):
            with patch("django.utils.timezone.now", return_value=self.started_at):
                browser.force_login(self.user)
        if self.login_model() is not LegacySession:
            # The migration transfers old signed records without changing their key/data/deadline.
            legacy = LegacySession.objects.get(session_key=browser.session.session_key)
            self.login_model().objects.create(session_key=legacy.session_key, user_id=self.user.pk,
                session_data=legacy.session_data, expire_date=legacy.expire_date)
            legacy.delete()
        return browser

    def test_existing_unexpired_session_adopts_persistent_policy_on_next_request(self):
        browser = self.legacy_browser()
        session_key = browser.session.session_key
        with patch("django.utils.timezone.now", return_value=self.started_at + timedelta(hours=7)):
            response = browser.get("/api/me")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(browser.session.session_key, session_key)
        self.assertEqual(self.login_model().objects.get(session_key=session_key).expire_date,
                         self.started_at + timedelta(hours=7, days=30))
        self.assertTrue(response.cookies["sessionid"]["expires"])

    def test_existing_expired_session_is_not_revived_by_the_new_policy(self):
        browser = self.legacy_browser()
        with patch("django.utils.timezone.now", return_value=self.started_at + timedelta(hours=9)):
            response = browser.get("/api/me")
        self.assertEqual(response.status_code, 401)


class PersistentSessionStoreTests(TestCase):
    def test_saving_a_loaded_credential_after_revocation_does_not_recreate_it(self):
        from django.contrib.sessions.backends.base import UpdateError
        from .persistent_sessions import SessionStore
        original = SessionStore()
        original[SESSION_KEY] = "42"
        original.save()
        loaded = SessionStore(original.session_key)
        self.assertEqual(loaded[SESSION_KEY], "42")
        original.delete()
        with self.assertRaises(UpdateError):
            loaded.save()
        self.assertFalse(original.exists(original.session_key))

    def test_nested_session_data_changes_are_saved_even_when_modified_flag_is_false(self):
        from .persistent_sessions import SessionStore
        original = SessionStore()
        original[SESSION_KEY] = "42"
        original["nested"] = {"value": "before"}
        original.save()
        loaded = SessionStore(original.session_key)
        loaded["nested"]["value"] = "after"
        self.assertFalse(loaded.modified)
        loaded.save()
        self.assertEqual(SessionStore(original.session_key).load()["nested"]["value"], "after")

    def test_explicit_deadline_and_anonymous_sessions_keep_finite_expiry(self):
        from .persistent_sessions import SessionStore
        authenticated = SessionStore()
        authenticated[SESSION_KEY] = "42"
        authenticated.set_expiry(60)
        authenticated.save()
        anonymous = SessionStore()
        anonymous["anonymous-data"] = "value"
        anonymous.save()
        model = SessionStore.get_model_class()
        self.assertIsNotNone(model.objects.get(session_key=authenticated.session_key).expire_date)
        self.assertIsNotNone(model.objects.get(session_key=anonymous.session_key).expire_date)
        after_deadline = datetime.now(timezone.utc) + timedelta(minutes=2)
        with patch("django.utils.timezone.now", return_value=after_deadline):
            self.assertEqual(SessionStore(authenticated.session_key).load(), {})

    def test_explicit_absolute_deadline_cannot_be_extended_by_activity(self):
        from .persistent_sessions import SessionStore
        login = SessionStore()
        login[SESSION_KEY] = "42"
        deadline = datetime.now(timezone.utc) + timedelta(hours=2)
        login.set_expiry(deadline)
        login.save()
        with patch("django.utils.timezone.now", return_value=deadline - timedelta(hours=1)):
            active = SessionStore(login.session_key)
            self.assertEqual(active[SESSION_KEY], "42")
            active.authenticated_activity = True
            active.save()
            self.assertEqual(active.model.objects.get(pk=login.session_key).expire_date, deadline)

    def test_clearsessions_removes_expired_credentials_and_preserves_current_logins(self):
        from .persistent_sessions import SessionStore
        model = SessionStore.get_model_class()
        now = datetime.now(timezone.utc)
        model.objects.create(session_key="current-browser", session_data="signed", expire_date=now + timedelta(days=1))
        model.objects.create(session_key="expired-browser", session_data="signed", expire_date=now)
        with patch("django.utils.timezone.now", return_value=now):
            call_command("clearsessions")
            call_command("clearsessions")
        self.assertTrue(model.objects.filter(session_key="current-browser").exists())
        self.assertFalse(model.objects.filter(session_key="expired-browser").exists())

    def test_repeated_save_keeps_a_shortened_explicit_deadline(self):
        from .persistent_sessions import SessionStore
        store = SessionStore()
        store[SESSION_KEY] = "42"
        store.save()
        active = SessionStore(store.session_key)
        deadline = datetime.now(timezone.utc) + timedelta(hours=2)
        active.set_expiry(deadline)
        active.save()
        active["another"] = True
        active.save()
        self.assertEqual(store.model.objects.get(pk=store.session_key).expire_date, deadline)
        self.assertTrue(SessionStore(store.session_key)["another"])

    def test_late_save_cannot_revive_a_session_that_expired_in_flight(self):
        from django.contrib.sessions.backends.base import UpdateError
        from .persistent_sessions import SessionStore
        initial = SessionStore()
        initial[SESSION_KEY] = "42"
        initial.save()
        loaded = SessionStore(initial.session_key)
        self.assertEqual(loaded[SESSION_KEY], "42")
        due = loaded.model.objects.get(pk=initial.session_key).expire_date
        with patch("django.utils.timezone.now", return_value=due):
            loaded.authenticated_activity = True
            with self.assertRaises(UpdateError):
                loaded.save()
            with self.assertRaises(UpdateError):
                loaded.cycle_key()
            self.assertFalse(SessionStore(initial.session_key).load())

    def test_async_session_backend_uses_the_same_idle_and_revocation_rules(self):
        from .persistent_sessions import SessionStore

        async def exercise():
            store = SessionStore()
            await store.aset(SESSION_KEY, "42")
            await store.asave()
            session_key = store.session_key
            row = await SessionStore.get_model_class().objects.aget(session_key=session_key)
            self.assertEqual(row.expire_date, row.last_seen_at + timedelta(days=30))
            self.assertEqual(await SessionStore(session_key).aload(), {SESSION_KEY: "42"})
            with patch("django.utils.timezone.now", return_value=row.expire_date):
                self.assertEqual(await SessionStore(session_key).aload(), {})
                await SessionStore.aclear_expired()
                self.assertFalse(await store.aexists(session_key))
            other = SessionStore()
            await other.aset(SESSION_KEY, "42")
            await other.asave()
            await other.adelete(other.session_key)
            self.assertEqual(await SessionStore(other.session_key).aload(), {})

        async_to_sync(exercise)()
