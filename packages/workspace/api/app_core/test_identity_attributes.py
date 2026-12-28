"""Attribute filtering at the boundary between OAuth profiles and account policy."""

from django.test import SimpleTestCase

from .identity_contract import attribute_value
from .oauth_adapter import verified_profile
from .sso_config import validate_providers


class IdentityAttributeTests(SimpleTestCase):
    def provider(self, *paths):
        provider, = validate_providers([{
            "providerId": "directory", "displayName": "Directory", "clientId": "client",
            "clientSecret": "synthetic", "authorizeUrl": "https://id.example.test/auth",
            "tokenUrl": "https://id.example.test/token", "userinfoUrl": "https://id.example.test/me",
            "subjectField": "sub", "allowedAttributes": list(paths),
        }])
        return provider

    def test_only_explicit_leaves_cross_the_boundary_with_exact_types(self):
        profile = {
            "sub": "private-subject", "org": {"dept": "007", "rank": 0, "private": "hidden"},
            "org.dept": "literal-key", "roles": ["成员", " Staff "], "badgeNumbers": [7, -1],
            "nested": {"sensitive": "hidden"}, "isAdmin": True,
        }
        self.assertEqual(verified_profile(self.provider(), profile).attributes, ())
        provider = self.provider("org.dept", "org.rank", "roles", "badgeNumbers", "nested", "org.absent")
        identity = verified_profile(provider, profile)
        profile["roles"].append("late-change")
        self.assertEqual(dict(identity.attributes), {
            "org.dept": "007", "org.rank": 0, "roles": ("成员", " Staff "), "badgeNumbers": (7, -1),
        })
        self.assertEqual(identity.invalid_attributes, {"nested"})
        for key, value in identity.attributes:
            self.assertEqual(attribute_value(value), value)
            self.assertNotIn(key, repr(identity))
            self.assertNotIn(key, repr(provider.source))
            self.assertNotIn(key, repr(provider))
        for private in ("private-subject", "007", "成员", "Staff", "nested", "hidden"):
            self.assertNotIn(private, repr(identity))

    def test_missing_fields_are_distinct_from_present_but_invalid_fields(self):
        provider = self.provider("org.kind", "tier", "missing")
        for profile in ({}, {"org": {}}, {"org.kind": "literal"}, {"ORG": {"kind": "member"}}):
            identity = verified_profile(provider, {"sub": "user", **profile})
            self.assertEqual(identity.attributes, ())
            self.assertEqual(identity.invalid_attributes, frozenset())
        for invalid in (None, 0, "staff", [{"kind": "staff"}]):
            identity = verified_profile(provider, {"sub": "user", "org": invalid})
            self.assertEqual(identity.invalid_attributes, {"org.kind"})
            self.assertEqual(identity.attributes, ())

    def test_invalid_values_cannot_supply_partial_or_coerced_attributes(self):
        provider = self.provider("org.kind", "tier")
        for invalid in (None, True, False, 1.0, {}, "", " \t", "a\x00b", [], [[]], [True], [1, False],
                        [1, "1"], ["staff", 2], ["staff", None], ["staff", " "], ["staff", "x\x00"],
                        ["staff", {"role": "staff"}], [1.0, 2.0]):
            with self.subTest(invalid=invalid):
                identity = verified_profile(provider, {"sub": "user", "org": {"kind": invalid}, "tier": 1})
                self.assertEqual(identity.attributes, (("tier", 1),))
                self.assertEqual(identity.invalid_attributes, frozenset({"org.kind"}))
                self.assertNotIn("org.kind", repr(identity))
