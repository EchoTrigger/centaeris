"""Entra and Okta request shapes at the Django and PostgreSQL boundary."""
import json
import logging
from unittest.mock import patch as mock_patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from jsonschema import Draft202012Validator

from .models import (
    DirectoryConnection, DirectoryGroup, DirectoryUser, ExternalIdentity, IdentityAuditEvent,
    IdentityProviderRegistration, Installation, WorkspaceMembership,
)
from .scim_storage import DirectoryStorage
from .sso_logging import OAuthCallbackFilter
from .test_sso import BrowserFlow


SCIM = "/api/scim/v2"
ADMIN = "/api/admin/identity-providers/{providerId}/directory"
CORE = "urn:ietf:params:scim:schemas:core:2.0:"
MESSAGE = "urn:ietf:params:scim:api:messages:2.0:"
ENTRA = "https://login.microsoftonline.com/aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb/v2.0"
ORIGIN = "https://workspace.example.com"
MEDIA = "application/scim+json"


def provider(name, issuer):
    return {"providerId": name, "displayName": name, "protocol": "oidc", "issuer": issuer,
            "clientId": name + "-client", "clientSecret": "test-only-value"}


def patch(*operations):
    return {"schemas": [MESSAGE + "PatchOp"], "Operations": list(operations)}


@override_settings(WEB_ORIGIN=ORIGIN, SSO_PROVIDERS=[provider("entra", ENTRA), provider("okta", "https://org.example.com")])
class ScimTests(BrowserFlow, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from api.ninja_api import api
        cls.schema = api.get_openapi_schema()

    def setUp(self):
        super().setUp()
        self.admin = Client(enforce_csrf_checks=True)
        self.actor = get_user_model().objects.create_superuser(username="directory-admin")
        self.admin.force_login(self.actor)
        self.machine = Client(enforce_csrf_checks=True)

    def manage(self, owner="entra", action=None, *, code=200, revision=None, client=None):
        browser = client or self.admin
        url = ADMIN.format(providerId=owner)
        if action:
            if revision is None:
                revision = self.manage(owner)["activationRevision" if action == "enable" else "revision"]
            response = self.post(url, {"action": action, "revision": revision}, browser)
        else:
            response = browser.get(url)
        # A successful action can contain a one-time token.
        self.assertEqual(response.status_code, code)
        self.assertIn("no-store", response["Cache-Control"])
        responses = self.schema["paths"][ADMIN]["post" if action else "get"]["responses"]
        spec = next(value for key, value in responses.items() if str(code) == str(key))
        body = spec["content"]["application/json"]["schema"]
        Draft202012Validator({**body, "components": self.schema["components"]}).validate(response.json())
        return response.json()

    def send(self, token, method, path, body=None, *, status=200, query=None, media=MEDIA, client=None, **headers):
        if token:
            headers["HTTP_AUTHORIZATION"] = "Bearer " + token
        response = (client or self.machine).generic(
            method, SCIM + path, json.dumps(body) if body is not None else b"", media,
            query_params=query, **headers,
        )
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response["Content-Type"], MEDIA)
        self.assertIn("no-store", response["Cache-Control"])
        if status == 204:
            self.assertFalse(response.content)
            return None
        result = response.json()
        if status >= 400:
            self.assertEqual(result["status"], str(status))
            self.assertEqual(result["schemas"], [MESSAGE + "Error"])
        if status == 201:
            self.assertEqual(response["Location"], ORIGIN + SCIM + path.rstrip("/") + "/" + result["id"])
            self.assertEqual(response["ETag"], result["meta"]["version"])
        return result

    def create(self, token, username="alice", **attrs):
        data = {"schemas": [CORE + "User"], "externalId": str(uuid4()), "userName": username,
                "active": True, **attrs}
        return self.send(token, "POST", "/Users/", data, status=201, media="application/json")

    def group(self, token, members, name="Students"):
        return self.send(token, "POST", "/Groups", {
            "schemas": [CORE + "Group"], "displayName": name,
            "members": [{"value": user["id"]} for user in members],
        }, status=201)

    def test_revocation_invalidates_a_delayed_initial_token_request(self):
        initial = self.manage()["revision"]
        self.manage(action="rotate", revision=initial)
        revoked = self.manage(action="revoke")["directory"]
        self.assertFalse(revoked["hasToken"])
        rejected = self.manage(action="rotate", revision=initial, code=409)
        self.assertEqual(rejected["error"], "directory_changed")
        self.assertNotEqual(revoked["revision"], initial)
        self.assertEqual(self.manage(), revoked)
        self.assertEqual(IdentityAuditEvent.objects.filter(action="directory_rotate").count(), 1)
        self.assertTrue(self.manage(action="rotate", revision=revoked["revision"])["directory"]["hasToken"])

    def test_admin_and_machine_use_different_credentials(self):
        self.manage(client=self.browser, code=403)
        self.manage(client=self.machine, code=401)
        initial = self.manage()
        self.assertFalse(initial["managed"] or initial["hasToken"])
        self.assertEqual(initial["baseUrl"], ORIGIN + SCIM)
        url = ADMIN.format(providerId="entra")
        self.assertEqual(self.admin.post(url, {"action": "rotate", "revision": initial["revision"]},
                                         content_type="application/json").status_code, 403)
        token = self.manage(action="rotate")["token"]
        self.assertNotIn(token, str(self.manage()))
        self.assertNotEqual(DirectoryConnection.objects.get().token_digest, token)
        self.manage(action="rotate", revision=initial["revision"], code=409)
        self.send(None, "GET", "/Users", status=401, client=self.admin)
        self.send(token, "GET", "/Users", status=401, client=self.admin)
        self.send("unrelated-key", "GET", "/Users", status=401)
        self.assertEqual(self.manage(action="enable", code=409)["error"], "directory_not_ready")
        current = self.manage(action="rotate")["token"]
        self.send(token, "GET", "/Users", status=401)
        self.create(current)
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assertEqual(WorkspaceMembership.objects.count(), 1)
        enabled = self.manage(action="enable")["directory"]
        self.assertTrue(enabled["managed"])
        self.assertEqual(enabled["userCount"], 1)
        self.assertIsNotNone(enabled["lastSyncAt"])
        paused = self.manage(action="revoke")
        self.assertTrue(paused["directory"]["managed"])
        self.assertIsNone(paused["token"])
        self.send(current, "GET", "/Users", status=401)
        newer = self.manage(action="rotate")["token"]
        self.assertEqual(self.send(newer, "GET", "/Users")["totalResults"], 1)
        self.assertFalse(self.manage(action="disable")["directory"]["managed"])
        self.send(newer, "GET", "/Users", status=401)
        self.assertFalse(DirectoryConnection.objects.get().token_digest)

    def test_only_enabling_management_requires_a_current_roster(self):
        initial = self.manage(action="rotate")
        token, snapshot = initial["token"], initial["directory"]
        self.create(token)
        latest = self.manage()
        self.assertEqual(latest["providerRevision"], snapshot["providerRevision"])
        self.assertEqual(latest["revision"], snapshot["revision"])
        self.assertNotEqual(latest["activationRevision"], snapshot["activationRevision"])
        self.assertEqual(self.manage(action="enable", revision=snapshot["activationRevision"], code=409)["error"],
                         "directory_changed")
        enabled = self.manage(action="enable", revision=latest["activationRevision"])["directory"]
        self.create(token, "new-member")
        rotated = self.manage(action="rotate", revision=enabled["revision"])
        self.manage(action="revoke", revision=enabled["revision"], code=409)
        self.create(rotated["token"], "newer-member")
        self.manage(action="revoke", revision=rotated["directory"]["revision"])
        resumed = self.manage(action="rotate")
        self.create(resumed["token"], "final-member")
        self.manage(action="disable", revision=resumed["directory"]["revision"])
        self.send(resumed["token"], "GET", "/Users", status=401)

    def test_discovery_and_lookups_are_scoped_before_pagination(self):
        token = self.manage(action="rotate")["token"]
        other = self.manage("okta", "rotate")["token"]
        config = self.send(token, "GET", "/ServiceProviderConfig")
        self.assertTrue(config["filter"]["supported"] and config["patch"]["supported"])
        self.assertFalse(config["bulk"]["supported"] or config["changePassword"]["supported"])
        for resource in ("Schemas", "ResourceTypes"):
            self.assertGreaterEqual(self.send(token, "GET", "/" + resource)["totalResults"], 2)
        result = self.send(token, "GET", "/Users", query={"filter": 'userName eq "random"'})
        self.assertEqual((result["totalResults"], result["Resources"]), (0, []))
        user = self.create(token, displayName="Alice", password="unused-password")
        self.assertNotIn("password", user)
        self.assertNotIn("unused-password", str(DirectoryUser.objects.get().profile))
        self.create(other, externalId=user["externalId"])
        path = "/Users/" + user["id"]
        self.send(other, "GET", path, status=404)
        self.send(other, "DELETE", path, status=404)
        self.send(other, "POST", "/Groups", {"schemas": [CORE + "Group"], "displayName": "Group",
                  "members": [{"value": user["id"]}]}, status=400)
        self.assertFalse(DirectoryGroup.objects.exists())
        for query in ('userName eq "ALICE"', 'displayName eq "Alice"',
                      f'externalId eq "{user["externalId"]}" and userName eq "alice"'):
            page = self.send(token, "GET", "/Users", query={"filter": query, "count": "100", "startIndex": "1"})
            self.assertEqual([item["id"] for item in page["Resources"]], [user["id"]])
        self.send(token, "GET", "/Users", query={"filter": "not valid"}, status=400)
        self.send(token, "POST", "/Users", {"schemas": [CORE + "User"], "userName": "ALICE",
                  "externalId": str(uuid4())}, status=409)
        self.assertEqual(self.send(other, "GET", "/Users")["totalResults"], 1)

    def test_microsoft_empty_role_placeholder_is_not_a_role_mapping(self):
        token = self.manage(action="rotate")["token"]
        okta = self.manage("okta", "rotate")["token"]
        enterprise = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
        body = {
            "schemas": [CORE + "User", enterprise], "userName": "employee", "externalId": str(uuid4()),
            "active": True, "meta": {"resourceType": "User"}, "roles": [],
            "name": {"formatted": "A Person", "familyName": "Person", "givenName": "A"},
            "emails": [{"primary": True, "type": "work", "value": "employee@example.com"}],
        }
        self.send(okta, "POST", "/Users", body, status=400)
        for unexpected in ({"roles": [{"value": "owner"}]}, {"roles": None}, {"unmapped": []}):
            self.send(token, "POST", "/Users", body | unexpected, status=400)
        self.assertFalse(DirectoryUser.objects.exists())
        user = self.send(token, "POST", "/Users", body, status=201)
        self.assertNotIn("roles", user)
        self.assertNotIn("roles", DirectoryUser.objects.get().profile)
        self.assertEqual(user["name"], body["name"])
        self.assertEqual(user["emails"], body["emails"])
        self.assertFalse(ExternalIdentity.objects.exists())

    def test_microsoft_group_marker_does_not_enable_arbitrary_extensions(self):
        token = self.manage(action="rotate")["token"]
        okta = self.manage("okta", "rotate")["token"]
        marker = "http://schemas.microsoft.com/2006/11/ResourceManagement/ADSCIM/2.0/Group"
        group = {"schemas": [CORE + "Group", marker], "displayName": "Engineering",
                 "externalId": str(uuid4()), "meta": {"resourceType": "Group"}}
        self.send(okta, "POST", "/Groups", group, status=400)
        for invalid in ({marker: {"extra": True}}, {"schemas": [marker]},
                        {"schemas": [CORE + "Group", marker, "urn:example:other"]}):
            self.send(token, "POST", "/Groups", group | invalid, status=400)
        self.assertFalse(DirectoryGroup.objects.exists())
        created = self.send(token, "POST", "/Groups", group, status=201)
        self.assertEqual(created["schemas"], [CORE + "Group"])
        self.assertEqual(created["externalId"], group["externalId"])

    def test_microsoft_null_member_reference_removes_only_the_requested_user(self):
        token = self.manage(action="rotate")["token"]
        first, second = self.create(token), self.create(token, "bob")
        path = "/Groups/" + self.group(token, [second])["id"]
        member = {"$ref": None, "value": first["id"]}
        self.send(token, "PATCH", path, patch({"op": "Add", "path": "members", "value": [member]}), status=204)
        self.assertEqual({m["value"] for m in self.send(token, "GET", path)["members"]}, {first["id"], second["id"]})
        self.send(token, "PATCH", path, patch({
            "op": "Remove", "path": "members", "value": [{"type": "User"}],
        }), status=400)
        for attribute in ("members", "MEMBERS"):
            self.send(token, "PATCH", path, patch({"op": "Remove", "path": attribute, "value": [member]}), status=204)
            self.assertEqual([m["value"] for m in self.send(token, "GET", path)["members"]], [second["id"]])

    def test_search_parameters_reject_python_field_names(self):
        for owner in ("entra", "okta"):
            token = self.manage(owner, "rotate")["token"]
            group = self.group(token, [self.create(token)])
            search = {"schemas": [MESSAGE + "SearchRequest"]}
            for key, value, status in (("excluded_attributes", "members", 400), ("sort_by", "displayName", 400),
                                       ("sort_order", "ascending", 400), ("start_index", 2, 400),
                                       ("sortBy", "displayName", 501), ("excludedAttributes", "members", 200)):
                with self.subTest(owner=owner, key=key):
                    page = self.send(token, "GET", "/Groups", query={key: value}, status=status)
                    body = search | {key: [value] if value == "members" else value}
                    posted = self.send(token, "POST", "/Groups/.search", body, status=status)
                    if status == 200:
                        self.assertNotIn("members", page["Resources"][0])
                        self.assertEqual(posted, page)
            mixed = {"sortBy": "displayName", "sort_by": "displayName"}
            self.send(token, "GET", "/Groups", query=mixed, status=400)
            self.send(token, "POST", "/Groups/.search", search | mixed, status=400)
            path = "/Groups/" + group["id"]
            self.send(token, "GET", path, query={"excluded_attributes": "members"}, status=400)
            page = self.send(token, "GET", "/Groups", query={"other_parameter": "ignore"})
            self.assertEqual(page["Resources"], [group])

    def test_group_projections_treat_qualified_and_short_paths_equally(self):
        token = self.manage(action="rotate")["token"]
        user = self.create(token)
        group = self.group(token, [user])
        for path in ("/Groups", "/Groups/" + group["id"]):
            for name in ("members.value", CORE + "Group:members.value"):
                with self.subTest(path=path, attribute=name):
                    result = self.send(token, "GET", path, query={"attributes": name})
                    item = result["Resources"][0] if path == "/Groups" else result
                    self.assertEqual(item["members"], [{"value": user["id"]}])
                    self.assertNotIn("displayName", item)

    def test_users_project_direct_groups_in_their_own_directory(self):
        tokens = {owner: self.manage(owner, "rotate")["token"] for owner in ("okta", "entra")}
        for owner, token in tokens.items():
            with self.subTest(owner=owner):
                user, peer = self.create(token), self.create(token, "bob")
                group = self.group(token, [user])
                self.assertEqual([member["value"] for member in group["members"]], [user["id"]])
                # Even stale joins to another connection or a retired group must stay invisible.
                person = DirectoryUser.objects.get(pk=user["id"])
                person.directory_groups.add(
                    DirectoryGroup.objects.create(connection_id=owner, display_name="Retired", deleted_at=timezone.now()),
                    DirectoryGroup.objects.create(connection_id="entra" if owner == "okta" else "okta",
                                                  display_name="Elsewhere"),
                )
                path = "/Users/" + user["id"]
                expected = [{"value": group["id"], "type": "direct", "display": "Students",
                             "$ref": ORIGIN + SCIM + "/Groups/" + group["id"]}]
                for endpoint in (path, "/Users"):
                    for query, groups in (({}, expected), ({"attributes": "GROUPS"}, expected),
                                          ({"attributes": CORE + "User:groups.value"}, [{"value": group["id"]}]),
                                          ({"excludedAttributes": "groups"}, None), ({"attributes": "userName"}, None)):
                        result = self.send(token, "GET", endpoint, query=query)
                        if endpoint == "/Users":
                            people = {item["id"]: item for item in result["Resources"]}
                            self.assertNotIn("groups", people[peer["id"]])
                            result = people[user["id"]]
                        if groups is None:
                            self.assertNotIn("groups", result)
                        else:
                            self.assertEqual(result["groups"], groups)

    def test_group_changes_version_only_users_whose_memberships_change(self):
        token = self.manage("okta", "rotate")["token"]
        first, second, third = self.create(token), self.create(token, "bob"), self.create(token, "carol")

        def people():
            return {item["id"]: item for item in self.send(token, "GET", "/Users")["Resources"]}

        group = self.group(token, [first, second])
        path = "/Groups/" + group["id"]
        enrolled = people()
        self.send(token, "PATCH", "/Users/" + first["id"], patch({"op": "replace", "path": "active",
                  "value": False}), status=412, HTTP_IF_MATCH=first["meta"]["version"])
        self.assertEqual(enrolled[third["id"]], third)
        for user in (first, second):
            self.assertNotEqual(enrolled[user["id"]]["meta"]["version"], user["meta"]["version"])
        self.send(token, "PUT", path, {"schemas": [CORE + "Group"], "displayName": "Students",
                  "members": [{"value": user["id"]} for user in (second, third)]})
        changed = people()
        self.assertEqual(changed[second["id"]], enrolled[second["id"]])
        self.assertNotIn("groups", changed[first["id"]])
        for user in (first, third):
            self.assertNotEqual(changed[user["id"]]["meta"]["version"], enrolled[user["id"]]["meta"]["version"])
        self.send(token, "PUT", path, {"schemas": [CORE + "Group"], "displayName": "New"})
        renamed = people()
        self.send(token, "DELETE", path, status=204)
        removed = people()
        for user in (second, third):
            key = user["id"]
            self.assertEqual(renamed[key]["groups"][0]["display"], "New")
            self.assertNotIn("groups", removed[key])
            self.assertNotEqual(renamed[key]["meta"]["version"], changed[key]["meta"]["version"])
            self.assertNotEqual(removed[key]["meta"]["version"], renamed[key]["meta"]["version"])
        self.assertEqual(removed[first["id"]], changed[first["id"]])

    def test_only_scim_attribute_spellings_are_writable(self):
        for owner in ("entra", "okta"):
            with self.subTest(owner=owner):
                token = self.manage(owner, "rotate")["token"]
                body = {"schemas": [CORE + "User"], "userName": "alice", "externalId": str(uuid4())}
                for key, alias in (("userName", "user_name"), ("externalId", "external_id")):
                    invalid = body.copy()
                    invalid[alias] = invalid.pop(key)
                    self.send(token, "POST", "/Users", invalid, status=400)
                self.send(token, "POST", "/Users", body | {"name": {"given_name": "Alias"}}, status=400)
                self.assertFalse(DirectoryUser.objects.filter(connection_id=owner).exists())
                user = self.send(token, "POST", "/Users", {
                    "schemas": body["schemas"], "USERname": "alice", "ExternalID": body["externalId"],
                    "NAME": {"GivenNAME": "Alice"},
                }, status=201)
                self.assertEqual(user["name"], {"givenName": "Alice"})
                path = "/Users/" + user["id"]
                self.send(token, "PUT", path, body | {"display_name": "Alias"}, status=400)
                for change in ({"path": "name.given_name", "value": "Alias"},
                               {"path": "name", "value": {"given_name": "Alias"}},
                               {"value": {CORE + "User:display_name": "Alias"}}):
                    self.send(token, "PATCH", path, patch({"op": "replace", "path": "active", "value": False},
                              {"op": "replace", **change}), status=400)
                self.assertEqual(self.send(token, "GET", path), user)
                self.send(token, "PATCH", path, patch({
                    "op": "Replace", "path": "name.GIVENname", "value": "New",
                }), status=204)
                self.assertEqual(self.send(token, "GET", path)["name"]["givenName"], "New")
                for query in ({"attributes": "name.given_name"}, {"filter": 'user_name eq "alice"'}):
                    self.send(token, "GET", "/Users", query=query, status=400)
                group = "/Groups/" + self.group(token, [user])["id"]
                for field, status in (("ref", 400), ("$ref", 204)):
                    self.send(token, "PATCH", group, patch({
                        "op": "remove", "path": f'members[{field} eq "Users/{user["id"]}"]',
                    }), status=status)
                self.assertEqual(self.send(token, "GET", group)["members"], [])

    def test_declared_user_fields_round_trip_or_reject_unsupported_mappings(self):
        token = self.manage("okta", "rotate")["token"]
        definition = self.send(token, "GET", "/Schemas/" + CORE + "User")
        names = {a["name"] for a in definition["attributes"]}
        self.assertFalse(names & {"addresses", "phoneNumbers", "roles", "entitlements"})
        self.assertTrue({"emails", "displayName", "active"} <= names)
        self.send(token, "POST", "/Users", {"schemas": [CORE + "User"], "externalId": "stable", "userName": "one",
                  "phoneNumbers": [{"type": "work", "value": "123"}]}, status=400)
        self.assertFalse(DirectoryUser.objects.exists())
        enterprise = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
        fields = {"name": {"givenName": "Alice"}, "emails": [{"type": "work", "value": "alice@example.com"}],
                  "displayName": "Display", enterprise: {"department": "Development"}}
        user = self.create(token, schemas=[CORE + "User", enterprise], externalId="stable",
                           groups=[], locale="en-US", password="ignored-placeholder", **fields)
        self.assertNotIn("password", user)
        self.assertNotIn("ignored-placeholder", str(DirectoryUser.objects.get().profile))
        path = "/Users/" + user["id"]
        self.send(token, "PATCH", path, patch({
            "op": "replace", "path": 'addresses[type eq "work"].country', "value": "US",
        }), status=400)
        current = self.send(token, "GET", path)
        self.assertEqual(current["meta"]["version"], user["meta"]["version"])
        for key, value in fields.items():
            self.assertEqual(current[key], value)

    def test_entra_both_member_removals_and_account_changes(self):
        token = self.manage(action="rotate")["token"]
        first, second = self.create(token), self.create(token, "bob")
        group = self.group(token, [first, second])
        path = "/Groups/" + group["id"]
        page = self.send(token, "GET", "/Groups", query={
            "filter": 'displayName eq "Students"', "excludedAttributes": "members",
        })
        self.assertNotIn("members", page["Resources"][0])
        self.send(token, "PATCH", path, patch({
            "op": "Remove", "path": "members", "value": [{"value": first["id"]}],
        }), status=204)
        self.assertEqual([m["value"] for m in self.send(token, "GET", path)["members"]], [second["id"]])
        self.send(token, "PATCH", path, patch({
            "op": "remove", "path": f'members[value eq "{second["id"]}"]',
        }), status=204)
        self.assertFalse(self.send(token, "GET", path).get("members"))
        user_path = "/Users/" + first["id"]
        for value, enabled in (("False", False), (True, True), (False, False)):
            self.send(token, "PATCH", user_path, patch({"op": "Replace", "path": "active", "value": value}), status=204)
            self.assertIs(self.send(token, "GET", user_path)["active"], enabled)
        self.send(token, "DELETE", user_path, status=204)
        self.send(token, "GET", user_path, status=404)
        replacement = self.create(token, externalId=first["externalId"])
        self.assertNotEqual(replacement["id"], first["id"])

    def test_okta_put_group_replacement_version_and_failed_patch(self):
        token = self.manage("okta", "rotate")["token"]
        first = self.create(token, externalId="immutable-A")
        second = self.create(token, "bob", externalId="immutable-B")
        path = "/Users/" + first["id"]
        update = {"schemas": [CORE + "User"], "userName": "renamed", "externalId": "immutable-A", "active": False}
        saved = self.send(token, "PUT", path, update)
        self.assertEqual((saved["id"], saved["active"]), (first["id"], False))
        self.send(token, "PUT", path, dict(update, externalId="immutable-B"), status=400)
        self.send(token, "PUT", path, dict(update, userName="again"), status=412, HTTP_IF_MATCH=first["meta"]["version"])
        group = self.group(token, [first, second])
        path = "/Groups/" + group["id"]
        rename = {"schemas": [CORE + "Group"], "displayName": "Students 2"}
        self.send(token, "PUT", path, dict(rename, members=None), status=400)
        self.assertEqual(len(self.send(token, "PUT", path, rename)["members"]), 2)
        updated = self.send(token, "PUT", path, dict(rename, members=[{"value": first["id"]}]))
        self.assertEqual([m["value"] for m in updated["members"]], [first["id"]])
        self.send(token, "PATCH", path, patch(
            {"op": "replace", "path": "displayName", "value": "changed"},
            {"op": "add", "path": "members", "value": [{"value": str(uuid4())}]},
        ), status=400)
        self.assertEqual(self.send(token, "GET", path), updated)
        self.assertFalse(self.send(token, "PUT", path, dict(rename, members=[])).get("members"))
        self.assertTrue(IdentityAuditEvent.objects.filter(action="directory_request_failed").exists())

    def test_write_failure_rolls_back_membership_and_does_not_expose_the_request(self):
        token = self.manage(action="rotate")["token"]
        user = self.create(token)
        group = self.group(token, [user])
        path = "/Groups/" + group["id"]
        before = self.manage()
        with mock_patch.object(DirectoryStorage, "_record", side_effect=DatabaseError("private database detail")):
            error = self.send(token, "PUT", path, {
                "schemas": [CORE + "Group"], "displayName": "private group name", "members": [],
            }, status=500)
        self.assertEqual(self.send(token, "GET", path), group)
        self.assertEqual(self.manage(), before)
        event = IdentityAuditEvent.objects.get(action="directory_request_failed")
        self.assertEqual(event.reason_code, "scim_500")
        for private in (token, "private database detail", "private group name"):
            self.assertNotIn(private, str(error))
            self.assertNotIn(private, str(vars(event)))

    def test_connection_status_and_group_changes_do_not_activate_a_user(self):
        token = self.manage(action="rotate")["token"]
        original = self.create(token)
        path = "/Users/" + original["id"]
        self.manage(action="enable")
        self.send(token, "PATCH", path, patch({"op": "replace", "path": "active", "value": False}), status=204)
        self.group(token, [original])
        renamed = self.send(token, "PUT", path, {"schemas": [CORE + "User"], "userName": "alice-renamed"})
        self.assertIs(renamed["active"], False)
        self.assertEqual(renamed["externalId"], original["externalId"])
        IdentityProviderRegistration.objects.filter(pk="entra").update(enabled=False)
        self.send(token, "GET", path, status=403)
        self.manage(action="rotate", code=409)
        self.assertTrue(self.manage(action="revoke")["directory"]["managed"])
        self.assertFalse(self.manage(action="disable")["directory"]["managed"])

    def test_scim_lookup_filters_and_failures_are_private(self):
        token = self.manage(action="rotate")["token"]
        query = "sensitive-name"
        record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "%s %s %s %s %s",
                                   ("peer", "GET", SCIM + "/Users?filter=" + query, "1.1", 400), None)
        OAuthCallbackFilter().filter(record)
        self.assertNotIn(query, record.getMessage())
        self.assertIn("/Users", record.getMessage())
        error = self.send(token, "GET", "/Users", query={"filter": query}, status=400)
        audit = str(list(IdentityAuditEvent.objects.values()))
        for private in (query, token):
            self.assertNotIn(private, audit)
            self.assertNotIn(private, str(error))
        self.send(token, "POST", "/Users", {"schemas": [CORE + "User"], "userName": "one",
                  "externalId": str(uuid4()), "administrator": True}, status=400)
        self.assertFalse(DirectoryUser.objects.exists())
        self.send(token, "POST", "/Users", {"schemas": [CORE + "User"], "userName": "x"}, status=400)
        self.send(token, "GET", "/Users/not-a-uuid", status=404)
        with self.settings(INSTALL_MODE="web"):
            for state, status in (("pending", 403), ("blocked", 503)):
                Installation.objects.update(status=state, admin_id=None, workspace_id="")
                for path in ("", "/", "/Users"):
                    self.send(token, "GET", path, status=status)

    def test_over_one_hundred_users_are_paged_without_duplicates_or_foreign_counts(self):
        token = self.manage("okta", "rotate")["token"]
        other = self.manage(action="rotate")["token"]
        self.create(other)
        DirectoryUser.objects.bulk_create([
            DirectoryUser(connection_id="okta", external_id=str(n), user_name=f"user-{n}")
            for n in range(205)
        ])
        received = []
        for page, length in ((1, 100), (101, 100), (201, 5)):
            data = self.send(token, "GET", "/Users", query={"startIndex": page, "count": 100})
            self.assertEqual((data["totalResults"], data["startIndex"], data["itemsPerPage"]), (205, page, length))
            received.extend(item["id"] for item in data["Resources"])
        self.assertEqual(received, sorted(set(received)))
        self.assertEqual(len(received), 205)
        group = self.group(token, [{"id": i} for i in received])
        self.assertEqual({m["value"] for m in group["members"]}, set(received))
        path = "/Groups/" + group["id"]
        self.send(token, "PUT", path, {"schemas": [CORE + "Group"], "displayName": "New", "members": []})
        self.assertEqual(self.send(token, "GET", path)["members"], [])
        self.assertNotIn("members", self.send(token, "GET", path, query={"excludedAttributes": "members"}))
        self.assertEqual(self.send(token, "GET", "/Users", query={"count": 0})["Resources"], [])

    def test_profile_and_membership_have_distinct_authority_at_every_http_boundary(self):
        from urllib.parse import parse_qsl, urlsplit

        from .identity_groups import active_group_matches
        from .models import WorkspaceGroup
        from .test_federated_flows import json_endpoints
        from .test_oidc_adapter import OidcIssuer

        issuer = OidcIssuer("https://org.example.com", "okta-client")
        config = dict(provider("okta", issuer.issuer), provisioningMode="automatic",
                      workspaceIds=[self.workspace.pk], targetWorkspaceId=self.workspace.pk)
        self.enterContext(self.settings(SSO_PROVIDERS=[config]))
        documents = {issuer.issuer + "/.well-known/openid-configuration": issuer.metadata,
                     issuer.metadata["jwks_uri"]: issuer.jwks}
        json_endpoints(self, documents)

        def login():
            guest = Client(enforce_csrf_checks=True)
            response = self.post("/api/sso/okta/login", {"returnTo": "/workspaces"}, guest)
            query = dict(parse_qsl(urlsplit(response.json()["authorizationUrl"]).query))
            claims = issuer.id_claims(query["nonce"]) | {"scimId": "stable-id"}
            documents[issuer.metadata["token_endpoint"]] = {
                "token_type": "Bearer", "access_token": "fixture", "id_token": issuer.sign(claims),
            }
            documents[issuer.metadata["userinfo_endpoint"]] = {"sub": claims["sub"], "name": "Employee"}
            reply = guest.get("/api/sso/okta/callback", {"code": "ok", "state": query["state"]})
            self.assertEqual(reply["Location"], ORIGIN + "/workspaces")
            return guest

        original = login()
        token = self.manage("okta", "rotate")["token"]
        user = self.create(token, externalId="stable-id")
        user_path = "/Users/" + user["id"]
        group = self.group(token, [user])
        group_path = "/Groups/" + group["id"]
        self.assertEqual(self.manage("okta")["unmatchedCount"], 1)
        self.manage("okta", "enable", code=409)
        guest = login()
        self.assertEqual(self.manage("okta")["linkedCount"], 1)
        self.manage("okta", "enable")
        target = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Class")
        rules_path = f"/api/workspaces/{self.workspace.pk}/identity-groups"
        saved = self.post(rules_path + "/rules", {
            "revision": self.browser.get(rules_path).json()["revision"],
            "name": "Class", "providerId": "okta",
            "condition": {"kind": "directory", "directoryGroupId": group["id"]},
            "targets": [{"groupId": target.pk, "exclusiveSet": ""}], "excludedUserIds": [],
        })
        self.assertEqual(saved.status_code, 201, saved.content)
        self.assertFalse(active_group_matches(self.workspace.pk).exists())
        activated = self.post(rules_path + "/rules/" + saved.json()["id"] + "/activate", {
            "revision": self.browser.get(rules_path).json()["revision"],
        })
        self.assertEqual(activated.status_code, 204, activated.content)
        self.assertEqual(active_group_matches(self.workspace.pk).get().rule.target_id, target.pk)
        admitted = timezone.now()
        empty = {"schemas": [CORE + "Group"], "displayName": "Class", "members": []}
        self.send(token, "PUT", group_path, empty)
        self.assertFalse(active_group_matches(self.workspace.pk).exists())
        self.assertEqual(guest.get("/api/me").status_code, 200)
        self.send(token, "PUT", group_path, dict(empty, members=[{"value": user["id"]}]))
        self.assertTrue(active_group_matches(self.workspace.pk).exists())
        self.assertFalse(active_group_matches(self.workspace.pk, issued_at=admitted).exists())
        self.send(token, "DELETE", user_path, status=204)
        for browser in (guest, original):
            self.assertEqual(browser.get("/api/me").status_code, 401)
        identity = ExternalIdentity.objects.get()
        self.assertFalse(WorkspaceMembership.objects.filter(user=identity.user).exists())
        other = self.create(token, username="alice", externalId="different-id")
        self.assertIsNone(DirectoryUser.objects.get(pk=other["id"]).identity_id)
        self.send(token, "POST", "/Users", {
            "schemas": [CORE + "User"], "userName": "new-alice", "externalId": "stable-id",
        }, status=400)
        self.assertFalse(WorkspaceMembership.objects.filter(user=identity.user).exists())
        self.assertIsNotNone(DirectoryUser.objects.get(pk=user["id"]).identity_id)
        replacement = self.create(token, username="new-alice", externalId="stable-id")
        self.assertNotEqual(user["id"], replacement["id"])
        self.assertEqual(DirectoryUser.objects.get(pk=replacement["id"]).identity_id, identity.pk)
        self.assertFalse(active_group_matches(self.workspace.pk).exists())
        self.assertEqual(login().get("/api/me").status_code, 200)
        self.assertEqual(ExternalIdentity.objects.count(), 1)
        self.assertEqual(guest.get("/api/me").status_code, 401)
        self.assertFalse(active_group_matches(self.workspace.pk).exists())
