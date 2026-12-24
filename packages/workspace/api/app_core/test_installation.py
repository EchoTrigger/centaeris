import hashlib
import io
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connections
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone

from .installation import issue_token
from .migration_testing import isolated_migration_database
from .models import Installation, Workspace, WorkspaceGroup, WorkspaceMembership


TOKEN = "installation-token-for-a-disposable-test"
ORIGIN = "http://localhost:6767"
EMAIL = "admin@example.test"
PASSWORD = "A-sufficiently-long-passphrase-4"


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def post(token=TOKEN, email=EMAIL, password=PASSWORD, *, csrf=True, origin=ORIGIN):
    client = Client(enforce_csrf_checks=True)
    headers = {"HTTP_ORIGIN": origin}
    if csrf:
        headers["HTTP_X_CSRFTOKEN"] = client.get("/api/csrf").json()["csrfToken"]
    return client.post("/api/install", {"token": token, "email": email, "password": password},
                       content_type="application/json", **headers)


def race(first, second):
    barrier = threading.Barrier(2, timeout=10)

    def run(operation):
        try:
            barrier.wait()
            return operation()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(run, (first, second)))


@override_settings(INSTALL_MODE="web", WEB_ORIGIN=ORIGIN, CSRF_TRUSTED_ORIGINS=[ORIGIN])
class InstallationTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        self.assertEqual(Installation.objects.get().status, "pending")
        self.assertEqual(self.issue(), "issued\n")

    def issue(self, token=TOKEN, rotate=False):
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(digest(token) + "\n")):
            call_command("installation_token", rotate=rotate, stdout=output)
        return output.getvalue()

    def test_pending_gate_and_missing_state(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        status = self.client.get("/api/install/status")
        self.assertEqual(status.json(), {"pending": True})
        self.assertIn("no-store", status["Cache-Control"])
        for path in ("/api/login", "/api/workspaces", "/api/internal", "/api/sso"):
            self.assertEqual(self.client.post(path).json(), {"error": "installation_required"})
        with self.assertRaises(CommandError):
            call_command("bootstrap_superadmin")
        with patch("app_core.http.installation.installation_state", side_effect=DatabaseError):
            self.assertEqual(self.client.get("/api/install/status").status_code, 503)
        Installation.objects.all().delete()
        for path in ("/api/install/status", "/api/login", "/api/install"):
            self.assertEqual(self.client.post(path).status_code, 503)
        with self.assertRaises(CommandError):
            self.issue()
        self.assertFalse(Installation.objects.exists())

    async def test_pending_blocks_asgi_mcp_and_multipart_before_reservation(self):
        import httpx
        from api.asgi import WorkspaceApplication

        transport = httpx.ASGITransport(app=WorkspaceApplication())
        async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client:
            with patch("app_core.upload_ingress.reserve_ingress") as reserve:
                self.assertEqual((await client.post("/internal/mcp", json={})).status_code, 403)
                self.assertEqual((await client.post("/api/library", files={"file": b"test"})).status_code, 403)
                reserve.assert_not_called()

    def test_background_wait_and_automation_restart(self):
        service = ["celery", "-A", "api.material_queue:app", "worker", "--loglevel=WARNING"]

        def finish(_seconds):
            self.assertEqual(post().status_code, 200)

        with patch("os.execvp") as start, patch("time.sleep", side_effect=finish) as wait:
            call_command("wait_for_installation", "--", *service)
        wait.assert_called_once()
        start.assert_called_once_with("celery", service)
        with self.settings(INSTALL_MODE="automation"):
            call_command("bootstrap_superadmin", if_needed=True)
            with self.assertRaises(CommandError):
                self.issue()

    def test_invalid_input_and_conflicts(self):
        with patch("sys.stdin", io.StringIO("invalid\n")), self.assertRaises(CommandError):
            call_command("installation_token", rotate=True)
        self.assertEqual(post(token="").json(), {"error": "installation_invalid"})
        get_user_model().objects.create_user(username="conflicting")
        self.assertEqual(self.client.get("/api/install/status").status_code, 503)
        self.assertEqual(post().status_code, 503)
        with self.assertRaises(CommandError):
            self.issue(rotate=True)

    def test_csrf_invalid_expired_and_rate_limit(self):
        self.assertEqual(post(csrf=False).status_code, 403)
        self.assertEqual(post(origin="https://invalid.example").status_code, 403)
        self.assertEqual(post(password="short").status_code, 400)
        self.assertEqual(post(email="invalid").status_code, 400)
        Installation.objects.update(expires_at=timezone.now())
        self.assertEqual(post().status_code, 400)
        for _ in range(7):
            self.assertEqual(post("incorrect").status_code, 400)
        self.assertEqual(post().status_code, 429)
        self.assertFalse(get_user_model().objects.exists())

    def test_rotate_replay_restart_and_login(self):
        self.assertEqual(self.issue("unused"), "pending\n")
        self.assertEqual(self.issue("new-token", rotate=True), "issued\n")
        self.assertEqual(post().status_code, 400)
        self.assertEqual(post("new-token").json(), {"pending": False})
        self.assertEqual(self.client.get("/api/install/status").json(), {"pending": False})
        self.assertEqual(post("new-token").status_code, 409)
        self.assertEqual(self.issue(), "complete\n")
        with self.assertRaises(CommandError):
            self.issue(rotate=True)
        self.assertEqual(self.client.post("/api/login", {"email": EMAIL, "password": PASSWORD},
                                         content_type="application/json").status_code, 200)
        get_user_model().objects.update(is_active=False)
        self.assertEqual(self.client.get("/api/install/status").json(), {"pending": False})

    def test_competing_emails(self):
        results = race(lambda: post().status_code, lambda: post(email="other@example.test").status_code)
        self.assertCountEqual(results, [200, 409])
        state = Installation.objects.get()
        self.assertEqual(state.status, "complete")
        self.assertEqual(state.token_digest, "")
        self.assertIsNone(state.expires_at)
        self.assertEqual(get_user_model().objects.get().pk, state.admin_id)
        self.assertEqual(Workspace.objects.get().pk, state.workspace_id)
        self.assertEqual(WorkspaceMembership.objects.get().role, "owner")
        self.assertEqual(WorkspaceGroup.objects.get().kind, "all_members")

    def test_rotation_with_submission(self):
        def rotate():
            try:
                return issue_token(digest("next"), rotate=True)
            except CommandError:
                return "closed"

        results = race(lambda: post().status_code, rotate)
        self.assertIn(results, ([200, "closed"], [400, "issued"]))
        if results[0] == 400:
            self.assertEqual(post("next").status_code, 200)
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_every_stage_rolls_back(self):
        entities = (get_user_model(), Workspace, WorkspaceMembership, WorkspaceGroup)
        for model in (*entities, Installation):
            original = model.save

            def interrupted(instance, *args, **kwargs):
                original(instance, *args, **kwargs)
                if model != Installation or instance.status == "complete":
                    raise DatabaseError("simulated interrupted write")

            with self.subTest(model=model), patch.object(model, "save", interrupted):
                self.assertEqual(post().status_code, 503)
                for entity in entities:
                    self.assertFalse(entity.objects.exists())
                self.assertEqual(Installation.objects.get().token_digest, digest(TOKEN))
        self.assertEqual(post().status_code, 200)


class InstallationMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_fresh_schema_proof_survives_interrupted_migration(self):
        with isolated_migration_database(None) as db:
            call_command("migrate", "app_core", "0085", database=db.alias, interactive=False, verbosity=0)
            self.assertIn("centaeris_initial_schema", db.introspection.table_names())
            db.close()
            call_command("migrate", database=db.alias, interactive=False, verbosity=0)
            self.assertEqual(Installation.objects.using(db.alias).get().status, "pending")
            self.assertNotIn("centaeris_initial_schema", db.introspection.table_names())

    def test_existing_or_unverified_database_never_opens(self):
        previous = [("app_core", "0085_canonical_text_index")]
        target = [("app_core", "0086_installation")]
        with isolated_migration_database(previous) as db:
            alias = db.alias
            MigrationExecutor(db).migrate(target)
            self.assertEqual(Installation.objects.using(alias).get().status, "blocked")
            MigrationExecutor(db).migrate(previous)
            old = MigrationExecutor(db).loader.project_state(previous).apps
            user = old.get_model("auth", "User").objects.using(alias).create(
                username="renamed", password="preserved", is_superuser=True, is_staff=True)
            workspace = old.get_model("app_core", "Workspace").objects.using(alias).create(
                name="Renamed", createdBy_id=user.pk)
            old.get_model("app_core", "WorkspaceMembership").objects.using(alias).create(
                user_id=user.pk, role="owner", workspace_id=workspace.pk)
            old.get_model("app_core", "WorkspaceGroup").objects.using(alias).create(
                workspace_id=workspace.pk, kind="all_members", name="全体成员", createdBy_id=user.pk)
            MigrationExecutor(db).migrate(target)
            state = Installation.objects.using(alias).get()
            self.assertEqual((state.status, state.admin_id, state.workspace_id), ("complete", user.pk, workspace.pk))
            self.assertEqual(get_user_model().objects.using(alias).get().password, "preserved")
