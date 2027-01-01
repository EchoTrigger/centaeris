"""Exercise the same management API and OpenAPI contract as workspace administrators."""
from uuid import uuid4

from jsonschema import Draft202012Validator


ROOT = "/api/workspaces/{workspace_id}/identity-groups"
RULE = "/rules/{rule_id}"
EXCLUSIVE = "/groups/{group_id}/exclusive-set"
CONTRIBUTORS = "/groups/{group_id}/members/{membership_id}/rules"


class RuleHttp:
    def rule_request(self, method="get", route="", payload=None, *, status=200, browser=None, csrf=True, **ids):
        client = browser or self.browser
        headers = {}
        if csrf and method != "get":
            headers["HTTP_X_CSRFTOKEN"] = client.get("/api/csrf").json()["csrfToken"]
        path = ROOT + route
        response = getattr(client, method)(
            path.format(workspace_id=self.workspace.pk, **ids), payload, content_type="application/json", **headers,
        )
        self.assertEqual(response.status_code, status, response.content)
        operation = self.schema["paths"][path][method]
        if payload is not None and 200 <= status < 300:
            body = operation["requestBody"]["content"]["application/json"]["schema"]
            Draft202012Validator({**body, "components": self.schema["components"]}).validate(payload)
        responses = operation["responses"]
        definition = next(value for key, value in responses.items() if str(key) == str(status))
        schema = definition["content"]["application/json"]["schema"]
        Draft202012Validator({**schema, "components": self.schema["components"]}).validate(response.json())
        for private in (b"directory-name", b"Private", b"private-value"):
            self.assertNotIn(private, response.content)
        if hasattr(self, "server"):
            self.assertNotIn(self.server.client_secret.encode(), response.content)
        return response.json()

    def preview_rule(self, intent, *, revision=None, status=200, **fields):
        revision = revision or self.rule_request()["revision"]
        result = self.rule_request("post", "/preview", {
            "revision": revision, "intent": intent, **fields,
        }, status=status)
        if status == 200:
            self.assertEqual((result["revision"], result["intent"]), (revision, intent))
        return result

    def save_candidate(self, rule, rule_id=None, *, status=None):
        data = {"revision": self.rule_request()["revision"], "requestId": str(uuid4()), "rule": rule}
        if rule_id is None:
            return self.rule_request("post", "/rules", data, status=status or 201)
        return self.rule_request("put", RULE, data, rule_id=rule_id, status=status or 200)

    def rule_action(self, intent, rule_id, **options):
        revision = self.rule_request()["revision"]
        preview = self.preview_rule(intent, revision=revision, ruleId=rule_id, **options)
        self.assertEqual(preview["kind"], "impact")
        self.assertEqual(preview["subject"], {"kind": "rule", "ruleId": rule_id})
        self.assertTrue(preview["confirmation"])
        self.assertTrue(preview["expiresAt"])
        request_id = str(uuid4())
        result = self.rule_request("post", RULE + "/" + intent, {
            "revision": revision, "requestId": request_id, "confirmation": preview["confirmation"], **options,
        }, rule_id=rule_id)
        self.assertEqual((result["kind"], result["intent"], result["requestId"]), ("applied", intent, request_id))
        self.assertEqual(result["subject"], preview["subject"])
        self.assertEqual(result["impact"], preview["impact"])
        return result

    def publish_rule(self, rule):
        draft = self.save_candidate(rule)
        self.rule_action("activate", draft["ruleId"])
        return draft["ruleId"]

    def set_exclusive(self, group_id, exclusive_set):
        revision = self.rule_request()["revision"]
        preview = self.preview_rule(
            "changeExclusiveSet", revision=revision, groupId=group_id, exclusiveSet=exclusive_set,
        )
        self.assertEqual(preview["kind"], "impact")
        self.assertEqual(preview["subject"], {"kind": "group", "groupId": group_id})
        result = self.rule_request("put", EXCLUSIVE, {
            "revision": revision, "requestId": str(uuid4()), "confirmation": preview["confirmation"],
            "exclusiveSet": exclusive_set,
        }, group_id=group_id)
        self.assertEqual(result["subject"], preview["subject"])
        self.assertEqual(result["intent"], "changeExclusiveSet")
        self.assertEqual(result["impact"], preview["impact"])
        return result

    def assert_restricted_removal(self, rule_id, group_id):
        self.rule_action("deactivate", rule_id)
        preview = self.preview_rule("delete", ruleId=rule_id, removeAssignments=True)
        self.assertEqual(preview["kind"], "conflict")
        self.assertEqual(preview["issues"], [{"scope": "target", "groupId": group_id, "reason": "restricted_source"}])
        self.assertNotIn("confirmation", preview)
        self.rule_request("post", RULE + "/delete", {
            "revision": self.rule_request()["revision"], "requestId": str(uuid4()),
            "confirmation": "invalid", "removeAssignments": True,
        }, rule_id=rule_id, status=409)
