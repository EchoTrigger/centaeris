from unittest import TestCase

from pydantic import ValidationError

from .identity_cel import evaluate_batch
from .identity_cel_contract import CelBatch
from .identity_contract import VerifiedIdentity
from .identity_mapping import GroupConditions


def matches(rule, principal, allowed):
    attrs = tuple(pair for pair in principal.attributes if pair[0] in allowed)
    batch = CelBatch((rule.model_dump_json().encode(),), attrs, allowed, "v1", principal.invalid_attributes & allowed)
    result, = evaluate_batch(batch)
    return result


def condition(name, operator, *values):
    return {"attribute": name, "operator": operator, "values": list(values)}


class GroupConditionTests(TestCase):
    def setUp(self):
        self.allowed = frozenset({"person.category", "units", "level", "missing"})
        self.principal = VerifiedIdentity(
            "campus", "opaque", "", frozenset({"login"}),
            attributes=(("person.category", "student"), ("level", 7), ("units", ("sales", "arts"))),
        )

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
                rule = GroupConditions(match="all", conditions=[item])
                self.assertEqual(matches(rule, self.principal, self.allowed), expected)

    def test_allowed_missing_and_malformed_are_different(self):
        items = [condition("level", "equals", 7), condition("missing", "exists")]
        rule = GroupConditions(match="any", conditions=items)
        self.assertTrue(matches(rule, self.principal, self.allowed))
        self.assertFalse(matches(GroupConditions(match="all", conditions=items), self.principal, self.allowed))
        self.assertFalse(matches(rule, self.principal, self.allowed - {"missing"}))
        invalid = VerifiedIdentity(
            "campus", "opaque", "", frozenset({"login"}),
            attributes=(("level", 7),), invalid_attributes=frozenset({"missing"}),
        )
        self.assertFalse(matches(rule, invalid, self.allowed))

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
