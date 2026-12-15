from datetime import timedelta

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from .models import Artifact, Session
from .session_record_test_fixtures import SessionRecordFixture


class SessionOutputsTests(SessionRecordFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.url = f"/api/sessions/{self.session.id}/outputs"
        self.now = timezone.now()

    def artifact(self, run, key, *, status="published", published_at=None, deleted_at=None):
        return Artifact.objects.create(
            id=key, workspace=self.workspace, agent_run=run, session=run.session, createdBy=self.user,
            displayName="Original name", safeFilename="report.txt", sizeBytes=4,
            sha256="sha256:" + "a" * 64, storageKey=f"private/{key}",
            storageWriteStarted=True, storageVersionId="fixture-version", status=status,
            publishedAt=published_at or self.now, deletedAt=deleted_at,
        )

    def output(self, key, published_at=None):
        return {
            "artifactRef": f"artifact:{key}", "filename": "report.txt",
            "downloadUrl": f"/api/artifacts/{key}/download",
            "publishedAt": (published_at or self.now).isoformat(),
        }

    def test_outputs_span_runs_without_transcript_events_and_ignore_unavailable_files(self):
        run = self.message_run(self.session)
        self.artifact(run, "staged", status="staging")
        self.artifact(run, "removed", deleted_at=self.now)
        other = Session.objects.create(workspace=self.workspace, owner=self.user)
        self.artifact(self.message_run(other), "other")
        self.assertEqual(self.client.get(self.url).json(), {
            "sessionId": self.session.id, "outputs": [], "nextCursor": None,
        })
        earlier = self.now - timedelta(days=1)
        self.artifact(run, "z-old", published_at=earlier)
        run.status = "completed"
        run.save(update_fields=["status"])
        current = self.message_run(self.session)
        self.artifact(current, "a-new")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.json(), {
            "sessionId": self.session.id,
            "outputs": [self.output("a-new"), self.output("z-old", earlier)],
            "nextCursor": None,
        })

    def test_cursor_survives_ties_new_publications_and_removal_of_the_anchor(self):
        run = self.message_run(self.session)
        for index in range(7):
            self.artifact(run, f"file-{index}")
        page = self.client.get(self.url).json()
        self.assertEqual(page["outputs"], [self.output(f"file-{i}") for i in range(6, 1, -1)])
        cursor = page["nextCursor"]
        self.assertIsInstance(cursor, str)
        self.artifact(run, "latest", published_at=self.now + timedelta(seconds=1))
        Artifact.objects.filter(pk="file-2").update(deletedAt=self.now)
        self.assertEqual(self.client.get(self.url, {"cursor": cursor}).json(), {
            "sessionId": self.session.id, "outputs": [self.output("file-1"), self.output("file-0")],
            "nextCursor": None,
        })
        other = Session.objects.create(workspace=self.workspace, owner=self.user)
        for url, token in (
            (f"/api/sessions/{other.id}/outputs", cursor),
            (self.url, cursor + "x"),
        ):
            response = self.client.get(url, {"cursor": token})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json(), {"error": "session_outputs_cursor_invalid"})
        self.membership.delete()
        response = self.client.get(self.url, {"cursor": cursor})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "session_not_found"})

    def test_rejects_non_scalar_unknown_and_empty_parameters(self):
        for query in ({"cursor": ["a", "b"]}, {"limit": "10"}, {"cursor": ""}, {"cursor": "x" * 4097}):
            with self.subTest(query=query):
                response = self.client.get(self.url, query)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"error": "session_outputs_query_invalid"})

    def test_only_a_current_member_owning_an_interactive_unpurged_session_can_list(self):
        api_session = Session.objects.create(workspace=self.workspace, owner=self.user, purpose="agentRunApi")
        purged = Session.objects.create(
            workspace=self.workspace, owner=self.user, status="deleted", deletedAt=self.now, purgedAt=self.now,
        )
        for session_id in (api_session.id, purged.id, "missing"):
            response = self.client.get(f"/api/sessions/{session_id}/outputs")
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), {"error": "session_not_found"})
        self.client.force_login(self.other)
        response = self.client.get(self.url, {"cursor": "invalid"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "session_not_found"})
        self.client.logout()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "authentication_required"})


class SessionOutputsOpenApiTests(SimpleTestCase):
    def test_outputs_schema_exposes_only_public_file_fields_and_an_optional_cursor(self):
        from api.ninja_api import api

        schema = api.get_openapi_schema()
        operation = schema["paths"]["/api/sessions/{session_id}/outputs"]["get"]
        parameters = {(p["in"], p["name"]): p.get("required", False) for p in operation["parameters"]}
        self.assertEqual(parameters, {("path", "session_id"): True, ("query", "cursor"): False})
        responses = {str(code): value for code, value in operation["responses"].items()}
        definitions = schema["components"]["schemas"]
        body_ref = responses["200"]["content"]["application/json"]["schema"]["$ref"]
        body = definitions[body_ref.rsplit("/", 1)[-1]]
        outputs = body["properties"]["outputs"]
        self.assertEqual(outputs["maxItems"], 5)
        item = definitions[outputs["items"]["$ref"].rsplit("/", 1)[-1]]
        for obj, fields in (
            (body, {"sessionId", "outputs", "nextCursor"}),
            (item, {"artifactRef", "filename", "downloadUrl", "publishedAt"}),
        ):
            self.assertEqual(set(obj["properties"]), fields)
            self.assertEqual(set(obj["required"]), fields)
            self.assertIs(obj["additionalProperties"], False)
        self.assertEqual(item["properties"]["publishedAt"]["format"], "date-time")
        for code in ("400", "401", "404", "500"):
            error = responses[code]["content"]["application/json"]["schema"]
            self.assertEqual(set(definitions[error["$ref"].rsplit("/", 1)[-1]]["properties"]), {"error"})
