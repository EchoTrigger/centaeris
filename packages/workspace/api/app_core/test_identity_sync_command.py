"""Exercise the operator command against real login and membership records."""
from io import BytesIO, StringIO, TextIOWrapper
import json
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import ExternalIdentity, IdentitySubjectState, IdentitySyncReceipt, WorkspaceMembership
from .test_identity_provisioning import ProvisioningFlow
from .test_managed_identity_providers import ORIGIN


@override_settings(WEB_ORIGIN=ORIGIN)
class PersonnelCommandTests(ProvisioningFlow, TestCase):
    def setUp(self):
        super().setUp()
        self.enable()
        self.guest = self.sign_in()
        self.identity = ExternalIdentity.objects.get()

    def batch(self, kind="snapshot", **extra):
        return json.dumps({
            "requestId": str(uuid4()), "providerId": "campus", "observedAt": timezone.now().isoformat(),
            "kind": kind, "people": [], **extra,
        }).encode()

    def invoke(self, body, *args):
        out = StringIO()
        with TextIOWrapper(BytesIO(body)) as stdin, patch("sys.stdin", stdin):
            call_command("sync_identity_people", *args, stdout=out)
        return json.loads(out.getvalue())

    def test_preview_and_confirm_exact_snapshot_then_replay(self):
        body = self.batch()
        preview = self.invoke(body)
        self.assertEqual((preview["status"], preview["counts"]["suspend"]), ("preview", 1))
        self.assertFalse(IdentitySubjectState.objects.exists())
        self.assertEqual(self.guest.get("/api/me").status_code, 200)
        for args in (("--apply",), ("--apply", "--confirm", "wrong")):
            with self.assertRaisesRegex(CommandError, "^identity_sync_preview_changed$"):
                self.invoke(body, *args)
        with self.assertRaisesRegex(CommandError, "^identity_sync_confirmation_requires_apply$"):
            self.invoke(body, "--confirm", preview["confirmation"])
        self.assertFalse(IdentitySyncReceipt.objects.exists())
        self.assertEqual(self.guest.get("/api/me").status_code, 200)
        args = ("--apply", "--confirm", preview["confirmation"])
        completed = self.invoke(body, *args)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(self.invoke(body, *args), completed)
        self.assertEqual(IdentitySyncReceipt.objects.count(), 1)
        self.assertEqual(self.guest.get("/api/me").status_code, 401)

    def test_same_time_suspension_requires_a_new_preview_before_restoring(self):
        observed = timezone.now().isoformat()
        person = {"subject": self.identity.subject, "enabled": True}
        self.invoke(self.batch("delta", observedAt=observed, people=[person]), "--apply")
        snapshot = self.batch(people=[person])
        preview = self.invoke(snapshot)
        self.assertEqual(preview["counts"]["refresh"], 1)
        stop = self.batch("delta", observedAt=observed, people=[{**person, "enabled": False}])
        self.invoke(stop, "--apply")
        with self.assertRaisesRegex(CommandError, "^identity_sync_preview_changed$"):
            self.invoke(snapshot, "--apply", "--confirm", preview["confirmation"])
        self.assertFalse(IdentitySubjectState.objects.get().enabled)
        self.assertEqual(self.invoke(snapshot)["counts"]["restore"], 1)

    def test_partial_is_not_a_roster_and_delta_can_revoke_without_confirmation(self):
        partial = self.invoke(self.batch("partial"), "--apply")
        self.assertEqual(partial["counts"]["suspend"], 0)
        self.assertEqual(self.guest.get("/api/me").status_code, 200)
        body = self.batch("delta", people=[{"subject": self.identity.subject, "enabled": False}])
        preview = self.invoke(body)
        self.assertEqual(preview["counts"]["suspend"], 1)
        self.assertEqual(self.guest.get("/api/me").status_code, 200)
        result = self.invoke(body, "--apply")
        self.assertEqual(set(result), {"requestId", "counts", "status"})
        self.assertEqual(result["counts"]["suspend"], 1)
        self.assertNotIn(self.identity.subject, json.dumps(result))
        self.assertEqual(self.guest.get("/api/me").status_code, 401)

    def test_storage_error_does_not_print_personnel_data_or_commit_a_partial_change(self):
        body = self.batch("delta", people=[{"subject": self.identity.subject, "enabled": False}])
        with patch.object(IdentitySyncReceipt.objects, "get_or_create", side_effect=DatabaseError("private-person")):
            with self.assertRaisesRegex(CommandError, "^identity_sync_database_error$"):
                self.invoke(body, "--apply")
        self.assertFalse(IdentitySubjectState.objects.exists())
        self.assertFalse(IdentitySyncReceipt.objects.exists())
        self.assertEqual(self.guest.get("/api/me").status_code, 200)

    def test_malformed_or_ambiguous_input_fails_without_disclosing_the_payload(self):
        person = {"subject": "private-person", "enabled": False}
        raw = self.batch("delta", people=[person])
        for invalid in (
            b"", b"[]", b"\xff", raw[:-1], raw + raw, self.batch(unexpected="private"),
            self.batch(observedAt=123), self.batch(observedAt="2026-01-01T00:00:00"),
            raw.replace(b'"enabled": false', b'"enabled": true, "enabled": false'),
            raw.replace(b'"delta"', b'"snapshot", "kind": "delta"'),
            self.batch(people=[person, person]), self.batch(people=[{**person, "enabled": "false"}]),
            self.batch(people=[{"subject": "private-person", "enabled": True, "attributes": {"x": float("nan")}}]),
        ):
            with self.assertRaisesRegex(CommandError, "^identity_sync_invalid_input$"):
                self.invoke(invalid, "--apply")
        with self.assertRaisesRegex(CommandError, "^sso_provider_unavailable$"):
            self.invoke(self.batch("delta", providerId="unknown"), "--apply")
        self.assertFalse(IdentitySubjectState.objects.exists())
        self.assertFalse(IdentitySyncReceipt.objects.exists())
        self.assertTrue(WorkspaceMembership.objects.filter(user=self.identity.user).exists())
