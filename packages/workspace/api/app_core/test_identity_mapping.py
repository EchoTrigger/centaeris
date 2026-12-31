from unittest import TestCase

from pydantic import ValidationError

from .identity_cel_basic import BasicRule, evaluate_basic
from .identity_contract import VerifiedIdentity
from .identity_mapping import GroupConditions


def condition(name, operator, *values):
    return {"attribute": name, "operator": operator, "values": list(values)}


class GroupConditionTests(TestCase):
    def setUp(self):
        self.allowed = frozenset({"person.category", "units", "level", "missing"})
        self.principal = VerifiedIdentity(
            "campus", "opaque", "", frozenset({"login"}),
            attributes=(("person.category", "student"), ("level", 7), ("units", ("sales", "arts"))),
        )

    def matches(self, rule, allowed, principal=None):
        principal = principal or self.principal
        return evaluate_basic(rule, dict(principal.attributes), allowed, principal.invalid_attributes)

    def test_only_distinctly_typed_values_can_match(self):
        for item, expected in [
            (condition("person.category", "equals", "student"), True),
            (condition("person.category", "equals", "Student"), False),
            (condition("level", "equals", "7"), False),
            (condition("level", "in", 3, 7), True),
            (condition("level", "in", "3", "7"), False),
            (condition("units", "contains", "arts"), True),
            (condition("units", "contains", "art"), False),
            (condition("person.category", "contains", "student"), False),
            (condition("person.category", "exists"), True),
            (condition("missing", "exists"), False),
            (condition("missing", "in", "anyone"), False),
        ]:
            with self.subTest(item=item):
                rule = BasicRule(match="all", conditions=[item])
                self.assertEqual(self.matches(rule, self.allowed), expected)

    def test_allowed_missing_and_malformed_are_different(self):
        items = [condition("level", "equals", 7), condition("missing", "exists")]
        rule = BasicRule(match="any", conditions=items)
        self.assertTrue(self.matches(rule, self.allowed))
        self.assertFalse(self.matches(BasicRule(match="all", conditions=items), self.allowed))
        self.assertFalse(self.matches(rule, self.allowed - {"missing"}))
        invalid = VerifiedIdentity(
            "campus", "opaque", "", frozenset({"login"}),
            attributes=(("level", 7),), invalid_attributes=frozenset({"missing"}),
        )
        self.assertFalse(self.matches(rule, self.allowed, invalid))

    def test_invalid_rules_cannot_become_fallback_grants(self):
        for item in [
            condition("level", "equals", True), condition("level", "equals", 7.0),
            condition("level", "equals", 2**53), condition("units", "in", "7", 7),
            condition("level", "in", 7, 7), condition("level", "in"), condition("units", "contains"),
            condition("level", "exists", 7), condition("units", "equals", " "),
            condition("level", "regex", ".*"), condition("person..category", "exists"),
            condition("units", "equals", {"$ref": "other"}), {"$ref": "other"},
        ]:
            with self.subTest(item=item), self.assertRaises(ValidationError):
                GroupConditions(match="any", conditions=[item])
        with self.assertRaises(ValidationError):
            GroupConditions(match="all", conditions=[])
        with self.assertRaises(ValidationError):
            GroupConditions(match="any", conditions=[condition("units", "exists")], unknown=True)
