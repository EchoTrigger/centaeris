"""Personal text files use authenticated, conditional saves and literal byte revisions."""

from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from jsonschema import Draft202012Validator

from .models import LibraryNoteRevision, LibraryNoteSaveReceipt, UserLibraryObject
from .tests import streaming_response_bytes


class LibraryTextTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="text-writer")
        self.client.force_login(self.user)

    def upload(self, name="demo.txt", body=b"original", mime="text/plain"):
        response = self.client.post("/api/library", {"files": SimpleUploadedFile(name, body, content_type=mime)})
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["objects"][0]["id"]

    def put(self, key, client=None, **changes):
        body = {"saveId": uuid4().hex, "baseGeneration": 1, "text": "changed", **changes}
        return (client or self.client).put(f"/api/library/{key}/text", data=body, content_type="application/json")

    def test_openapi_and_strict_save_payload(self):
        from api.ninja_api import api
        schema = api.get_openapi_schema()
        operations = schema["paths"]["/api/library/{library_object_id}/text"]
        request = operations["put"]["requestBody"]["content"]["application/json"]["schema"]
        validator = Draft202012Validator({**request, "components": schema["components"]})
        payload = {"saveId": uuid4().hex, "baseGeneration": 1, "text": "valid"}
        validator.validate(payload)
        key = self.upload()
        for changes in ({"base_generation": 1}, {"baseGeneration": True}, {"text": None}, {"displayName": "rename"}):
            with self.subTest(changes=changes):
                self.assertFalse(validator.is_valid({**payload, **changes}))
                response = self.put(key, **changes)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"error": "library_text_request_invalid"})
        for method, response, expected in (
            ("get", self.client.get(f"/api/library/{key}/text"), 200),
            ("put", self.put(key, **payload), 200),
            ("put", self.put(key), 409),
            ("get", self.client.get(f"/api/library/{self.upload('file.pdf')}/text"), 415),
        ):
            self.assertEqual(response.status_code, expected, response.content)
            responses = {str(code): value for code, value in operations[method]["responses"].items()}
            contract = responses[str(expected)]["content"]["application/json"]["schema"]
            Draft202012Validator({**contract, "components": schema["components"]}).validate(response.json())

    def test_roundtrip_history_replay_conflict_rename_and_restore(self):
        original = "\ufeffone\r\ntwo\nthree\r"
        key = self.upload("demo.MD", original.encode(), "text/markdown; charset=utf-8")
        url = f"/api/library/{key}"
        self.assertEqual(self.client.get(url + "/text").json()["text"], "one\ntwo\nthree\n")
        self.assertEqual(self.put(key, text="one\ntwo\nthree\n").json()["appliedGeneration"], 1)
        self.assertFalse(LibraryNoteRevision.objects.exists())
        operation = {"saveId": uuid4().hex, "text": "one\n改动\nthree\n"}
        result = self.put(key, **operation).json()
        self.assertEqual(result["appliedGeneration"], 2)
        item = UserLibraryObject.objects.get(pk=key)
        self.assertEqual(item.objectKind, "file")
        changed = "\ufeffone\r\n改动\nthree\r"
        self.assertEqual(list(item.noteRevisions.order_by("generation").values_list("markdown", flat=True)),
                         [original, changed])
        self.assertEqual(streaming_response_bytes(self.client.get(url + "/download")), changed.encode())
        self.assertEqual(self.put(key).json()["error"], "note_generation_conflict")
        self.assertEqual(self.put(key, saveId=operation["saveId"]).json()["error"], "note_save_id_conflict")
        self.assertEqual(self.put(key, baseGeneration=2, text="last").json()["appliedGeneration"], 3)
        self.assertEqual(self.put(key, **operation).json(), result)
        self.assertEqual(self.client.get(url + "/text").json()["text"], "last")
        renamed = self.client.patch(url, data={"displayName": "renamed.md"}, content_type="application/json")
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 200)
        self.assertEqual(self.put(key, **operation).status_code, 404)
        self.assertEqual(self.client.post(url + "/restore").status_code, 200)
        opened = self.client.get(url + "/text").json()
        self.assertEqual((opened["object"]["contentGeneration"], opened["object"]["displayName"], opened["text"]),
                         (4, "renamed.md", "last"))

    def test_supported_files_include_personal_artifact_copies(self):
        for extension in ("txt", "log", "md", "markdown", "json", "jsonl", "yaml", "yml", "ini", "toml"):
            with self.subTest(extension=extension):
                key = self.upload(f"file.{extension}", b"", "application/octet-stream")
                if extension == "txt":
                    UserLibraryObject.objects.filter(pk=key).update(objectKind="savedArtifact")
                self.assertEqual(self.client.get(f"/api/library/{key}/text").json()["text"], "")
                self.assertEqual(self.put(key).status_code, 200)
                self.assertEqual(self.client.get(f"/api/library/{key}/text").json()["text"], "changed")

    def test_read_only_formats_binary_mime_and_size(self):
        for name, body, mime in (
            ("image.png", b"data", "image/png"), ("doc.docx", b"data", "text/plain"),
            ("sheet.csv", b"a,b", "text/plain"), ("renamed.txt", b"data", "application/pdf"),
            ("file.yml", b"\xff", "text/yaml"), ("binary.log", b"f\x00", "text/plain"),
            ("renamed.txt", b"%PDF-1.6", "application/octet-stream"),
        ):
            with self.subTest(name=name):
                key = self.upload(name, body, mime)
                for response in (self.client.get(f"/api/library/{key}/text"), self.put(key)):
                    self.assertEqual(response.status_code, 415)
                    self.assertEqual(response.json(), {"error": "library_text_unsupported"})
        key = self.upload("demo.txt", b"\r\n")
        self.assertEqual(self.put(key, text="a" * (1024 * 1024 - 1) + "\n").status_code, 413)
        for invalid in ("a\x00", "a\r\n", "\ufefftext", "%PDF-1.7"):
            self.assertEqual(self.put(key, text=invalid).status_code, 400)
        UserLibraryObject.objects.filter(pk=key).update(sizeBytes=1024 * 1024 + 1)
        self.assertEqual(self.client.get(f"/api/library/{key}/text").status_code, 415)
        self.assertFalse(LibraryNoteRevision.objects.exists())

    def test_requires_owner_csrf_and_session(self):
        key = self.upload()
        path = f"/api/library/{key}/text"
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.get(path).status_code, 401)
        self.assertEqual(self.put(key, client).status_code, 401)
        client.force_login(self.user)
        self.assertEqual(self.put(key, client).status_code, 403)
        self.client.force_login(get_user_model().objects.create_user(username="other-user"))
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.put(key).status_code, 404)
        self.assertFalse(LibraryNoteSaveReceipt.objects.exists())

    def test_mismatched_bytes_and_changed_metadata_are_never_adopted(self):
        key = self.upload()
        with patch("app_core.note_content.StoredObject.open", side_effect=lambda: BytesIO(b"tampered")):
            self.assertEqual(self.client.get(f"/api/library/{key}/text").status_code, 409)
            self.assertEqual(self.put(key).status_code, 409)

        def rename_while_reading():
            UserLibraryObject.objects.filter(pk=key).update(displayName="renamed.txt")
            return BytesIO(b"original")

        with patch("app_core.note_content.StoredObject.open", side_effect=rename_while_reading):
            self.assertEqual(self.put(key).json(), {"error": "note_generation_conflict"})
        self.assertFalse(LibraryNoteRevision.objects.exists())
        self.assertFalse(LibraryNoteSaveReceipt.objects.exists())
