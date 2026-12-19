from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone
from jsonschema import Draft202012Validator

from api.ninja_api import api
from app_core.models import (
    Session,
    Source,
    SourceGrant,
    SourceObject,
    UserLibraryObject,
    Workspace,
    WorkspaceGroup,
    WorkspaceMembership,
)


class TrashProjectionTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user(username="owner@example.test")
        self.member = User.objects.create_user(username="member@example.test")
        self.workspace = Workspace.objects.create(
            name="Default",
            createdBy=self.owner,
        )
        WorkspaceMembership.objects.create(
            workspace=self.workspace,
            user=self.owner,
            role="owner",
        )
        WorkspaceMembership.objects.create(
            workspace=self.workspace,
            user=self.member,
            role="member",
        )
        self.session = Session.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            title="Needle Session",
            status="deleted",
            deletedAt=timezone.now(),
            deletedBy=self.owner,
        )
        self.source = Source.objects.create(
            workspace=self.workspace,
            sourceType="fileTree",
            name="Deleted Source",
            status="ready",
            createdBy=self.owner,
        )
        self.folder = UserLibraryObject.objects.create(
            owner=self.owner,
            displayName="Private Folder",
            objectKind="folder",
            contentType="application/vnd.centaeris.folder",
            sizeBytes=0,
            status="ready",
        )
        self.client.force_login(self.owner)
        self.assertEqual(
            self.client.delete(
                f"/api/workspaces/{self.workspace.id}/sources/{self.source.id}"
            ).status_code,
            200,
        )
        self.assertEqual(self.client.delete(f"/api/library/{self.folder.id}").status_code, 200)
        self.files = [
            UserLibraryObject.objects.create(
                owner=self.owner, displayName=name, objectKind=kind, status="deleted",
                deletedAt=timezone.now(), deletedBy=self.owner, deletedFromStatus="ready",
            )
            for name, kind in (("Uploaded file", "file"), ("Uploaded image", "image"), ("Saved output", "savedArtifact"))
        ]
        UserLibraryObject.objects.create(
            owner=self.owner, displayName="Private Note", objectKind="note", status="deleted",
            deletedAt=timezone.now(), deletedBy=self.owner, deletedFromStatus="ready",
        )

    def test_trash_lists_only_library_files_and_binds_cursor(self):
        for item in (self.session, self.source, self.folder):
            item.refresh_from_db()
            self.assertEqual(item.deletedBy_id, self.owner.id)

        response = self.client.get(f"/api/workspaces/{self.workspace.id}/trash", {"kind": "library"})
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual({item["id"] for item in payload["items"]}, {item.id for item in self.files})
        self.assertEqual({item["kind"] for item in payload["items"]}, {"library"})
        self.assertTrue(
            all(item["deletedBy"]["userId"] == str(self.owner.id) for item in payload["items"])
        )
        self.assertIn(
            {
                "kind": "libraryRoot",
                "id": None,
                "label": "私人",
                "scope": "privateLibrary",
            },
            payload["filterOptions"]["locations"],
        )

        searched = self.client.get(
            f"/api/workspaces/{self.workspace.id}/trash",
            {"query": "Needle"},
        ).json()
        self.assertEqual(searched["items"], [])
        private = self.client.get(
            f"/api/workspaces/{self.workspace.id}/trash",
            {"scope": "privateLibrary"},
        ).json()
        self.assertEqual({item["id"] for item in private["items"]}, {item.id for item in self.files})
        located = self.client.get(
            f"/api/workspaces/{self.workspace.id}/trash",
            {"locationKind": "workspace"},
        )
        self.assertEqual(located.status_code, 400)

        unsupported_kind = self.client.get(
            f"/api/workspaces/{self.workspace.id}/trash",
            {"kind": "session"},
        )
        self.assertEqual(unsupported_kind.status_code, 400)
        self.assertEqual(unsupported_kind.json(), {"error": "trash_filter_invalid"})

        with (
            patch("app_core.http.trash.TRASH_PAGE_SIZE", 1),
            patch("app_core.http.trash_pagination.TRASH_PAGE_SIZE", 1),
        ):
            first = self.client.get(f"/api/workspaces/{self.workspace.id}/trash").json()
            changed = self.client.get(
                f"/api/workspaces/{self.workspace.id}/trash",
                {"cursor": first["nextCursor"], "query": "Uploaded"},
            )
        self.assertEqual(changed.status_code, 400)
        self.assertEqual(changed.json(), {"error": "trash_cursor_invalid"})
        unknown = self.client.get(
            f"/api/workspaces/{self.workspace.id}/trash",
            {"banana": "1"},
        )
        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(unknown.json(), {"error": "trash_query_invalid"})
        invalid_actor = self.client.get(
            f"/api/workspaces/{self.workspace.id}/trash",
            {"deletedByUserId": "banana"},
        )
        self.assertEqual(invalid_actor.status_code, 400)
        self.assertEqual(invalid_actor.json(), {"error": "trash_filter_invalid"})

        restored = self.client.post(f"/api/sessions/{self.session.id}/restore")
        self.assertEqual(restored.status_code, 200)
        self.session.refresh_from_db()
        self.assertIsNone(self.session.deletedBy_id)

        self.client.force_login(self.member)
        other_view = self.client.get(f"/api/workspaces/{self.workspace.id}/trash").json()
        self.assertEqual(other_view["items"], [])

    def _deleted_source(self, name, **fields):
        return Source.objects.create(**{
            "workspace": self.workspace,
            "sourceType": "fileTree",
            "name": name,
            "status": "deleted",
            "createdBy": self.owner,
            "deletedBy": self.owner,
            "deletedFromStatus": "ready",
            "deletedAt": timezone.now(),
            **fields,
        })

    def _active_source(self, name="Field guide", workspace=None):
        return Source.objects.create(
            workspace=workspace or self.workspace, sourceType="fileTree", name=name,
            status="ready", createdBy=self.owner,
        )

    def _deleted_file(self, source, path="reports/plan.md", **fields):
        return SourceObject.objects.create(**{
            "workspace": source.workspace, "source": source, "objectType": "file",
            "displayPath": path, "displayName": path.rsplit("/", 1)[-1],
            "sourceVersion": "version-1", "status": "deleted", "deletedFromStatus": "ready",
            "deletedAt": timezone.now(), "deletionGeneration": 3,
            **fields,
        })

    def test_source_object_trash_checks_write_access_before_paging_and_after_revocation(self):
        membership = WorkspaceMembership.objects.get(workspace=self.workspace, user=self.member)
        group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Editors", createdBy=self.owner)
        group.members.add(membership)
        files = {}
        for level in ("write", "control", "read"):
            source = self._active_source(level)
            files[level] = self._deleted_file(source)
            SourceGrant.objects.create(
                workspace=self.workspace, source=source, workspaceGroup=group,
                accessLevel=level, createdBy=self.owner,
            )
        other = Workspace.objects.create(name="Other", createdBy=self.member)
        WorkspaceMembership.objects.create(workspace=other, user=self.member, role="owner")
        self._deleted_file(self._active_source(workspace=other))
        self.client.force_login(self.member)
        path = f"/api/workspaces/{self.workspace.id}/trash"
        with (
            patch("app_core.http.trash.TRASH_PAGE_SIZE", 1),
            patch("app_core.http.trash_pagination.TRASH_PAGE_SIZE", 1),
        ):
            page = self.client.get(path, {"query": "pLaN"}).json()
            self.assertEqual([row["id"] for row in page["items"]], [files["control"].id])
            self.assertTrue(page["hasMore"])
            params = {"query": "pLaN", "cursor": page["nextCursor"]}
            self.assertEqual([row["id"] for row in self.client.get(path, params).json()["items"]], [files["write"].id])
            group.members.remove(membership)
            self.assertEqual(self.client.get(path, params).json()["items"], [])
        self.assertEqual(self.client.get(path).json()["items"], [])
        membership.role = "admin"
        membership.save(update_fields=["role"])
        items = self.client.get(path).json()["items"]
        self.assertEqual({row["id"] for row in items if row["kind"] == "sourceObject"}, {item.id for item in files.values()})

    def test_source_trash_uses_current_control_grants_before_paging(self):
        self.source.refresh_from_db()
        membership = WorkspaceMembership.objects.get(workspace=self.workspace, user=self.member)
        controllers = WorkspaceGroup.objects.create(
            workspace=self.workspace, name="Controllers", createdBy=self.owner,
        )
        controllers.members.add(membership)
        all_members = WorkspaceGroup.objects.create(
            workspace=self.workspace, name="Everyone", kind="all_members", createdBy=self.owner,
        )
        unrelated = WorkspaceGroup.objects.create(
            workspace=self.workspace, name="Other group", createdBy=self.owner,
        )
        shared = self._deleted_source("Deleted shared source")
        read_only = self._deleted_source("Deleted read-only source")
        write_only = self._deleted_source("Deleted write-only source")
        ungranted = self._deleted_source("Deleted own source", createdBy=self.member, deletedBy=self.member)
        hidden = self._deleted_source("Deleted hidden source")
        for source, group, level in (
            (self.source, controllers, "control"),
            (self.source, all_members, "write"),
            (shared, controllers, "control"),
            (shared, all_members, "control"),
            (read_only, controllers, "read"),
            (write_only, all_members, "write"),
            (hidden, unrelated, "control"),
        ):
            SourceGrant.objects.create(
                workspace=self.workspace, source=source, workspaceGroup=group,
                accessLevel=level, createdBy=self.owner,
            )
        other_workspace = Workspace.objects.create(name="Other", createdBy=self.member)
        WorkspaceMembership.objects.create(workspace=other_workspace, user=self.member, role="owner")
        self._deleted_source("Deleted outside this workspace", workspace=other_workspace)

        self.client.force_login(self.member)
        path = f"/api/workspaces/{self.workspace.id}/trash"
        with patch("app_core.http.trash_pagination.TRASH_PAGE_SIZE", 2):
            response = self.client.get(path, {"query": "dElEtEd"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {
            "items": [
                {
                    "id": source.id,
                    "kind": "source",
                    "title": source.name,
                    "deletedAt": source.deletedAt.isoformat(),
                    "expiresAt": (source.deletedAt + timedelta(days=30)).isoformat(),
                }
                for source in (shared, self.source)
            ],
            "filterOptions": {"locations": [], "deletedBy": []},
            "nextCursor": None,
            "hasMore": False,
        })

        controllers.members.remove(membership)
        result = self.client.get(path).json()
        self.assertEqual([item["id"] for item in result["items"]], [shared.id])
        membership.role = "admin"
        membership.save(update_fields=["role"])
        result = self.client.get(path).json()
        self.assertEqual(
            {item["id"] for item in result["items"]},
            {source.id for source in (self.source, shared, read_only, write_only, ungranted, hidden)},
        )

    def test_mixed_trash_includes_only_restorable_sources_and_keeps_private_filters(self):
        now = timezone.now()
        self._deleted_source("Expired source", deletedAt=now - timedelta(days=30))
        self._deleted_source("Purged source", purgedAt=now, deletedAt=now - timedelta(minutes=1))
        source = self._active_source()
        shared = self._deleted_file(source)
        self._deleted_file(source, "expired.md", deletedAt=now - timedelta(days=30))
        self._deleted_file(source, "purged.md", deletedAt=now - timedelta(days=1), purgedAt=now)
        self._deleted_file(source, "legacy.md", deletedFromStatus="")
        self._deleted_file(self.source, "in-deleted-source.md")
        path = f"/api/workspaces/{self.workspace.id}/trash"
        private_ids = {item.id for item in self.files}
        with patch("app_core.trash_retention.timezone.now", return_value=now):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual({item["id"] for item in response.json()["items"]}, private_ids | {self.source.id, shared.id})
        self.assertEqual([item["id"] for item in self.client.get(path, {"query": "field"}).json()["items"]], [shared.id])
        for filters in ({"kind": "library"}, {"scope": "privateLibrary"}, {"locationKind": "libraryRoot"}, {"deletedByUserId": str(self.owner.id)}):
            with self.subTest(filters=filters):
                private = self.client.get(path, filters).json()
                self.assertEqual({item["id"] for item in private["items"]}, private_ids)

    def test_mixed_trash_cursor_orders_ties_and_binds_workspace_and_query(self):
        now = timezone.now()
        first = self._deleted_source("Compass A", id="source_a", deletedAt=now)
        second = self._deleted_source("Compass Z", id="source_z", deletedAt=now)
        source = self._active_source()
        last_file = self._deleted_file(source, "Compass-z.md", id="file_z", deletedAt=now)
        first_file = self._deleted_file(source, "Compass-A.md", id="file_A", deletedAt=now)
        oldest = self._deleted_source("Compass Old", id="source_A", deletedAt=now - timedelta(seconds=1))
        personal = self.files[0]
        personal.displayName = "Compass.pdf"
        personal.deletedAt = now
        personal.save(update_fields=["displayName", "deletedAt"])
        other_workspace = Workspace.objects.create(name="Other", createdBy=self.owner)
        WorkspaceMembership.objects.create(workspace=other_workspace, user=self.owner, role="owner")
        path = f"/api/workspaces/{self.workspace.id}/trash"
        params = {"query": "cOmPaSS"}
        expected = (
            ("library", personal), ("source", first), ("source", second),
            ("sourceObject", first_file), ("sourceObject", last_file), ("source", oldest),
        )
        with (
            patch("app_core.http.trash.TRASH_PAGE_SIZE", 1),
            patch("app_core.http.trash_pagination.TRASH_PAGE_SIZE", 1),
        ):
            for index, (kind, record) in enumerate(expected):
                response = self.client.get(path, params)
                self.assertEqual(response.status_code, 200, response.content)
                page = response.json()
                self.assertEqual([(item["kind"], item["id"]) for item in page["items"]], [(kind, record.id)])
                self.assertEqual(page["hasMore"], index + 1 < len(expected))
                if index == 1:
                    source_cursor = page["nextCursor"]
                if page["hasMore"]:
                    self.assertIsInstance(page["nextCursor"], str)
                    params["cursor"] = page["nextCursor"]
                else:
                    self.assertIsNone(page["nextCursor"])
        for target, query in (
            (path, {"cursor": source_cursor}),
            (path, {"cursor": source_cursor, "query": "cOmPaSS", "kind": "library"}),
            (path, {"cursor": "!"}),
            (f"/api/workspaces/{other_workspace.id}/trash", {"cursor": source_cursor, "query": "cOmPaSS"}),
        ):
            with self.subTest(target=target, query=query):
                response = self.client.get(target, query)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json(), {"error": "trash_cursor_invalid"})

    def test_mixed_trash_http_and_openapi_contract(self):
        shared = self._deleted_file(self._active_source())
        path = f"/api/workspaces/{self.workspace.id}/trash"
        schema = api.get_openapi_schema()
        operation = schema["paths"]["/api/workspaces/{workspace_id}/trash"]["get"]
        self.assertEqual(
            {parameter["name"] for parameter in operation["parameters"] if parameter["in"] == "query"},
            {"query", "cursor", "kind", "scope", "locationKind", "locationId", "deletedByUserId"},
        )
        responses = {str(code): spec for code, spec in operation["responses"].items()}

        def validate(response, status):
            self.assertEqual(response.status_code, status, response.content)
            model = responses[str(status)]["content"]["application/json"]["schema"]
            validator = Draft202012Validator({**model, "components": schema["components"]})
            validator.validate(response.json())
            return validator

        validate(Client().get(path), 401)
        outsider = get_user_model().objects.create_user(username="outsider@example.test")
        client = Client()
        client.force_login(outsider)
        validate(client.get(path, {"scope": "privateLibrary"}), 404)
        response = self.client.get(path)
        validator = validate(response, 200)
        payload = response.json()
        self.assertFalse(validator.is_valid({**payload, "total": 1}))
        file = next(item for item in payload["items"] if item["kind"] == "sourceObject")
        self.assertEqual(file, {
            "kind": "sourceObject", "id": shared.id, "title": shared.displayPath,
            "sourceId": shared.source_id, "sourceName": shared.source.name, "deletionGeneration": 3,
            "canPurge": True,
            "deletedAt": shared.deletedAt.isoformat(),
            "expiresAt": (shared.deletedAt + timedelta(days=30)).isoformat(),
        })
        self.assertFalse(validator.is_valid({**payload, "items": [{**file, "deletion_generation": 3}]}))
        source = next(item for item in payload["items"] if item["kind"] == "source")
        self.assertFalse(validator.is_valid({
            **payload, "items": [{**source, "deletedBy": None}],
        }))
        for params in (
            {"unrecognized": "privateLibrary"},
            {"query": " "},
            {"query": ["Deleted", "Source"]},
            {"cursor": ["one", "two"]},
        ):
            with self.subTest(params=params):
                response = self.client.get(path, params)
                validate(response, 400)
                self.assertEqual(response.json(), {"error": "trash_query_invalid"})
