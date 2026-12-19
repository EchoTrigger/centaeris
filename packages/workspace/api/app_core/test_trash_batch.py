from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone
from jsonschema import Draft202012Validator

from .deleted_resource_gc import collect_deleted_resource_gc
from .models import SourceObject, UserLibraryObject, WorkspaceMembership
from .test_source_word_ingestion import WordSourceFixture
from .trash_retention import trash_cutoff


class TrashBatchTests(WordSourceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.trash = f"/api/workspaces/{self.workspace.pk}/trash"

    def post(self, action, *items, client=None):
        return (client or self.client).post(
            f"{self.trash}/{action}", {"items": list(items)}, content_type="application/json",
        )

    def batch(self, action, *items, client=None):
        response = self.post(action, *items, client=client)
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        self.assertCountEqual(result["succeeded"] + [x["index"] for x in result["failed"]], range(len(items)))
        return result

    def move_file(self, row):
        selection = {"id": row["objectId"], "sourceVersion": row["sourceVersion"]}
        result = self.client.post(
            f"{self.base}/objects/trash", {"objects": [selection]}, content_type="application/json",
        )
        self.assertEqual(result.json()["deletedIds"], [row["objectId"]])
        item = next(i for i in self.client.get(self.trash).json()["items"] if i["id"] == row["objectId"])
        return {key: item[key] for key in ("kind", "id", "sourceId", "deletionGeneration")}

    def private(self, kind="file"):
        item = UserLibraryObject.objects.create(
            owner=self.owner, objectKind=kind, displayName=f"Private {kind}", status="deleted",
            deletedAt=timezone.now(), deletedBy=self.owner, deletedFromStatus="ready",
        )
        return {"kind": "library", "id": item.pk, "deletedAt": item.deletedAt.isoformat()}

    def test_mixed_restore_path_conflict_and_purge_of_old_bytes_only(self):
        old = self.move_file(self.upload())
        old_key = SourceObject.objects.get(pk=old["id"]).storageKey
        new = self.upload(content=b"replacement")
        new_key = SourceObject.objects.get(pk=new["objectId"]).storageKey
        other = self.move_file(self.upload(path="different.docx"))
        private = self.private()
        result = self.batch("restore", private, old, other)
        self.assertEqual(result, {
            "succeeded": [0, 2], "failed": [{"index": 1, "error": "source_import_path_conflict"}],
        })
        self.assertEqual(UserLibraryObject.objects.get(pk=private["id"]).status, "ready")
        self.assertEqual(SourceObject.objects.get(pk=other["id"]).status, "ready")
        self.assertEqual(self.batch("purge", old), {"succeeded": [0], "failed": []})
        self.assertIsNotNone(SourceObject.objects.get(pk=old["id"]).purgedAt)
        self.assertEqual(self.client.get(self.trash).json()["items"], [])
        self.assertFalse(self.batch("restore", old)["succeeded"])
        self.assertTrue((self.storage_root / old_key).exists())
        collect_deleted_resource_gc(trash_cutoff(), False)
        self.assertFalse((self.storage_root / old_key).exists())
        self.assertEqual((self.storage_root / new_key).read_bytes(), b"replacement")

    def test_file_permissions_are_rechecked_after_listing(self):
        first = self.move_file(self.upload())
        second = self.move_file(self.upload(path="other.docx"))
        member = self.member_client("read")
        self.assertEqual(member.get(self.trash).json()["items"], [])
        self.assertFalse(self.batch("restore", first, client=member)["succeeded"])
        self.grant.accessLevel = "control"
        self.grant.save()
        self.assertEqual([x["canPurge"] for x in member.get(self.trash).json()["items"]], [True, True])
        self.grant.accessLevel = "write"
        self.grant.save()
        self.assertEqual([x["canPurge"] for x in member.get(self.trash).json()["items"]], [False, False])
        self.assertFalse(self.batch("purge", first, client=member)["succeeded"])
        self.assertEqual(self.batch("restore", first, client=member)["succeeded"], [0])
        self.grant.accessLevel = "control"
        self.grant.save()
        self.assertEqual(self.batch("purge", second, self.private(), client=member)["succeeded"], [0])

    def test_admin_can_purge_without_a_grant_but_not_another_users_private_file(self):
        admin = self.member_client()
        WorkspaceMembership.objects.filter(workspace=self.workspace, role="member").update(role="admin")
        file = self.move_file(self.upload())
        private = self.private()
        row, = admin.get(self.trash).json()["items"]
        self.assertTrue(row["canPurge"])
        self.assertEqual(self.batch("purge", private, file, client=admin)["succeeded"], [1])
        self.assertIsNone(UserLibraryObject.objects.get(pk=private["id"]).purgedAt)

    def test_stale_file_generation_and_deleted_parent_block_both_actions(self):
        uploaded = self.upload()
        first = self.move_file(uploaded)
        self.assertEqual(self.batch("restore", first)["succeeded"], [0])
        current = self.move_file(uploaded)
        for action in ("restore", "purge"):
            self.assertEqual(self.batch(action, first)["failed"], [{"index": 0, "error": "source_object_changed"}])
        self.assertEqual(self.client.delete(self.base).status_code, 200)
        for action in ("restore", "purge"):
            self.assertFalse(self.batch(action, current)["succeeded"])
        self.assertEqual(self.client.post(f"{self.base}/restore").status_code, 200)
        self.assertEqual(self.batch("restore", current)["succeeded"], [0])

    def test_older_trash_snapshot_and_unlisted_private_items_are_not_actionable(self):
        private = self.private()
        self.assertEqual(self.client.delete(self.base).status_code, 200)
        rows = self.client.get(self.trash).json()["items"]
        source = next(i for i in rows if i["kind"] == "source")
        shared = {key: source[key] for key in ("kind", "id", "deletedAt")}
        old = (timezone.now() - timedelta(days=1)).isoformat()
        hidden = self.private("folder")
        for action in ("restore", "purge"):
            result = self.batch(action, private | {"deletedAt": old}, shared | {"deletedAt": old}, hidden)
            self.assertEqual(result["succeeded"], [])
            self.assertEqual([failure["error"] for failure in result["failed"]],
                             ["library_object_changed", "source_changed", "library_object_not_found"])
        self.assertEqual(self.batch("restore", shared)["succeeded"], [0])
        self.assertEqual(self.batch("purge", private)["succeeded"], [0])

    def test_invalid_batch_never_mutates_first_valid_item(self):
        file = self.move_file(self.upload())
        extra = [file | {"id": f"other{i}"} for i in range(1000)]
        for items in (
            [], [file, file], [file, file | {"deletionGeneration": 2}], [file, *extra],
            [file, extra[0] | {"deletionGeneration": True}], [file, extra[0] | {"canPurge": True}],
            [file, {"kind": "library", "id": "other", "deleted_at": timezone.now().isoformat()}],
            [file, {"kind": "source", "id": "other", "deletedAt": "not-a-date"}],
        ):
            self.assertEqual(self.post("purge", *items).status_code, 400)
        self.assertEqual(self.post("purge?query=other", file).status_code, 400)
        self.assertIsNone(SourceObject.objects.get(pk=file["id"]).purgedAt)

    def test_openapi_authentication_membership_and_csrf(self):
        from api.urls import api

        schema = api.get_openapi_schema()
        private = self.private()
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.owner)
        outsider = Client()
        outsider.force_login(get_user_model().objects.create_user(username="trash-outsider"))
        for action in ("restore", "purge"):
            op = schema["paths"]["/api/workspaces/{workspace_id}/trash/" + action]["post"]
            request = op["requestBody"]["content"]["application/json"]["schema"]
            validator = Draft202012Validator({**request, "components": schema["components"]})
            validator.validate({"items": [private | {"id": str(i)} for i in range(1000)]})
            self.assertFalse(validator.is_valid({"items": []}))
            for client, code in ((Client(), 401), (protected, 403), (outsider, 404), (self.client, 200)):
                response = self.post(action, private, client=client)
                self.assertEqual(response.status_code, code, response.content)
                model = op["responses"][code]["content"]["application/json"]["schema"]
                Draft202012Validator({**model, "components": schema["components"]}).validate(response.json())
