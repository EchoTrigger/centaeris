import hashlib
import json
from unittest import TestCase

from app_core.managed_oauth import ProviderConfiguration
from app_core.sso_config import parse_providers


class OAuthConfigurationTests(TestCase):
    def configuration(self, **changes):
        return {"providerId": "example", "displayName": "Example", "clientId": "client",
            "clientSecret": "synthetic-private-secret", "authorizeUrl": "https://identity.example/authorize",
            "tokenUrl": "https://identity.example/token", "userinfoUrl": "https://identity.example/userinfo",
            "subjectField": "user.id", **changes}

    def parse(self, **changes):
        return parse_providers(json.dumps([self.configuration(**changes)]))[0]

    def test_disabled_configuration_is_empty(self):
        self.assertEqual(parse_providers("[]"), ())

    def test_invalid_configuration_never_reports_the_secret(self):
        for changes in [{"unexpected": True}, {"providerId": ""}, {"clientSecret": ""},
                {"scope": "openid profile"}, {"subjectField": "user..id"},
                {"tokenEndpointAuthMethod": "none"}, {"userinfoUrl": "https://user:password@identity.example/u"}]:
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(RuntimeError, "^Invalid OAuth provider configuration$"):
                    self.parse(**changes)

    def test_http_requires_explicit_test_mode(self):
        config = json.dumps([self.configuration(tokenUrl="http://127.0.0.1/token")])
        with self.assertRaises(RuntimeError):
            parse_providers(config)
        self.assertEqual(len(parse_providers(config, allow_insecure_http=True)), 1)

    def test_duplicate_provider_ids_fail(self):
        with self.assertRaises(RuntimeError):
            parse_providers(json.dumps([self.configuration(), self.configuration()]))

    def test_secret_rotation_preserves_identity_but_registration_changes_do_not(self):
        original = self.parse().fingerprint
        self.assertEqual(original, self.parse(clientSecret="rotated-test-secret", displayName="New label").fingerprint)
        self.assertNotEqual(original, self.parse(clientId="different-client").fingerprint)
        self.assertNotEqual(original, self.parse(subjectField="another.id").fingerprint)

    def test_attributes_require_unique_bounded_paths(self):
        paths = ["_org.dept-id", "a" * 128, "a.b.c.d.e.f.g.h", *(f"attr{i}" for i in range(29))]
        self.assertEqual(self.parse(allowedAttributes=paths).source.allowed_attributes, frozenset(paths))
        for invalid in (None, "org", {}, [False], [1], ["org", "org"], [""], [" "], ["a b"], ["a\n"],
                        ["a."], [".b"], ["a..b"], ["org.*"], ["org[0]"], ["a.1"], ["a" * 129],
                        ["a.b.c.d.e.f.g.h.i"], [*paths, "extra"]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                RuntimeError, "^Invalid OAuth provider configuration$"
            ):
                self.parse(allowedAttributes=invalid)
        with self.assertRaises(RuntimeError):
            self.parse(allowed_attributes=["org"])

    def test_deployed_attributes_change_only_the_configuration_revision(self):
        # Revisions of the original configuration with and without session options.
        for options, legacy in (
            ({}, "a5c400782858f041e27b3138ec7b646e44054f52cea03850b6c482dbf75b25cf"),
            ({"sessionLifetimeSeconds": 60, "logoutUrl": "https://identity.example/logout"},
             "642872ff2eef3244b3b93d7cb385995597b611cae0855f3c15eb32137def26cc"),
        ):
            original = self.parse(**options).source
            self.assertEqual(original.revision, legacy)
            self.assertEqual(self.parse(**options, allowedAttributes=[]).source, original)
            changed = self.parse(**options, allowedAttributes=["org.role"]).source
            self.assertEqual(changed.fingerprint, original.fingerprint)
            self.assertNotEqual(changed.revision, legacy)
            self.assertNotEqual(changed.revision, self.parse(**options, allowedAttributes=["org.team"]).revision)

    def test_managed_attributes_preserve_existing_revision_bytes_for_each_provisioning_mode(self):
        legacy = self.configuration(scope="", displayNameField="name", tokenEndpointAuthMethod="client_secret_basic",
                                    sessionLifetimeSeconds=None, logoutUrl=None, workspaceIds=["workspace"],
                                    showLoginButton=True, clientSecretRef="school")
        del legacy["providerId"], legacy["clientSecret"]
        for mode in ("linkOnly", "automatic", "approval"):
            data = dict(legacy)
            if mode != "linkOnly":
                data.update(provisioningMode=mode, targetWorkspaceId="workspace")
            payload = json.dumps(["example", data], sort_keys=True, separators=(",", ":")).encode()
            original = ProviderConfiguration.model_validate(data)
            source = original.source("example")
            self.assertEqual(source.revision, hashlib.sha256(payload).hexdigest())
            self.assertEqual(source.fingerprint, self.parse().fingerprint)
            empty = ProviderConfiguration.model_validate({**data, "allowedAttributes": []})
            self.assertEqual(empty.revision_data(), data)
            self.assertEqual(empty.source("example"), source)
            changed = ProviderConfiguration.model_validate({**data, "allowedAttributes": ["org.team"]})
            self.assertEqual(changed.source("example").fingerprint, source.fingerprint)
            self.assertNotEqual(changed.source("example").revision, source.revision)
