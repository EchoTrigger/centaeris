import random
from itertools import product
from unittest import TestCase

from jsonschema import Draft202012Validator
from pydantic import ValidationError

from .identity_cel_basic import BasicRule, evaluate_basic
from .identity_contract import VerifiedIdentity, attribute_value
from .identity_mapping import AttributeCondition, GroupConditions


# Frozen oracle for comparing CEL with the pre-migration membership contract.
class HistoricalCondition(AttributeCondition):
    def schema_fragment(self):
        if self.operator == "equals":
            constraint = {"const": self.values[0]}
        elif self.operator == "in":
            constraint = {"enum": self.values}
        elif self.operator == "contains":
            constraint = {"type": "array", "contains": {"const": self.values[0]}}
        else:
            return {"required": [self.attribute]}
        return {"required": [self.attribute], "properties": {self.attribute: constraint}}


class HistoricalRule(GroupConditions):
    conditions: list[HistoricalCondition]

    def matches(self, principal: VerifiedIdentity, allowed: frozenset[str]) -> bool:
        fields = self.attributes
        if not fields <= allowed or fields & principal.invalid_attributes:
            return False
        # Only generate a closed set of JSON Schema keywords. Never accept a schema from a request.
        keyword = "allOf" if self.match == "all" else "anyOf"
        validator = Draft202012Validator({keyword: [item.schema_fragment() for item in self.conditions]})
        return validator.is_valid({
            name: list(value) if isinstance(value, tuple) else value
            for name, value in principal.attributes if name in fields
        })


def condition(name, operator, *values):
    return {"attribute": name, "operator": operator, "values": list(values)}


def profile(raw):
    parsed = {key: attribute_value(value) for key, value in raw.items()}
    return VerifiedIdentity(
        "campus", "synthetic", "", frozenset({"login"}),
        attributes=tuple((k, v) for k, v in parsed.items() if v is not None),
        invalid_attributes=frozenset(k for k, v in parsed.items() if v is None),
    )


class BasicRuleTests(TestCase):
    def test_length_uses_only_valid_strings_and_counts_characters(self):
        rule = BasicRule(match="all", conditions=[condition("user", "lengthAtMost", 8)])
        for value, expected in [
            ("00000001", True), ("000000001", False), ("A0000001", True),
            ("1234567🚲", True), (" 12345678", False), (" ", False), ("", False),
            (7, False), (True, False), (["1"], False), (("1",), False), (None, False),
        ]:
            with self.subTest(value=value):
                self.assertIs(evaluate_basic(rule, {"user": value}, frozenset({"user"}), frozenset()), expected)

    def test_length_requires_one_positive_safe_integer_and_stays_out_of_the_live_schema(self):
        for values in ([], [0], [-1], [2**53], [True], ["8"], [8.0], [8, 9]):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                BasicRule(match="all", conditions=[condition("user", "lengthAtMost", *values)])
        with self.assertRaises(ValidationError):
            GroupConditions(match="all", conditions=[condition("user", "lengthAtMost", 8)])

    def test_any_skips_missing_but_cannot_hide_invalid_or_disallowed_fields(self):
        rule = BasicRule(match="any", conditions=[
            condition("dept", "equals", "A"), condition("user", "lengthAtMost", 8),
        ])
        allowed = frozenset({"dept", "user"})
        attrs = {"dept": "A"}
        self.assertTrue(evaluate_basic(rule, attrs, allowed, frozenset()))
        self.assertTrue(evaluate_basic(rule, {**attrs, "user": 123}, allowed, frozenset()))
        self.assertFalse(evaluate_basic(rule, attrs, allowed, frozenset({"user"})))
        self.assertFalse(evaluate_basic(rule, attrs, frozenset({"dept"}), frozenset()))

    def test_out_of_range_elements_do_not_mutate_the_input_or_hide_siblings(self):
        raw = {"ids": [2**70, 7], "code": -(2**70)}
        rule = BasicRule(match="all", conditions=[condition("ids", "contains", 7), condition("code", "exists")])
        self.assertTrue(evaluate_basic(rule, raw, frozenset(raw), frozenset()))
        self.assertEqual(raw, {"ids": [2**70, 7], "code": -(2**70)})

    def test_basic_matches_existing_group_conditions(self):
        safe = 2**53 - 1
        literal = 'Q"\\ \n || true 🚲'
        values = [
            "00000001", "000000001", "A0000001", "7", "007", " 7 ", "a", "A", "教师", literal,
            0, 7, -7, safe, -safe, 2**63 - 1, -(2**63), 2**63, -(2**63) - 1, 10**60,
        ]
        facts = values + [[v] for v in values] + [
            [7, 8], ["7", "8"], ["a", literal], [2**70, 7], [7, -(2**70)], ["a", False],
            [True], [], None, False, True, 7.0, "", " ", "\x00", {}, [1, "a"],
        ]
        checks = [("exists",), ("in", *range(64)), ("in", "007", "7", literal, "教师"), ("in", -safe, 0, 7, safe)]
        checks.extend(product(("equals", "contains"), values[:15]))
        first, second = "org.kind", "second-key"
        samples = [
            (profile({**one, **two}), frozenset(allowed))
            for one in [*({first: v} for v in facts), {}]
            for two in [{}, {second: "ok"}, {second: "no"}, {second: True}]
            for allowed in [(first, second), (second,), (first,)]
        ]
        comparisons = matches = 0

        def compare(match, items, examples):
            nonlocal comparisons, matches
            old = HistoricalRule(match=match, conditions=items)
            rule = BasicRule(match=match, conditions=items)
            for principal, allowed in examples:
                expected = old.matches(principal, allowed)
                actual = evaluate_basic(rule, dict(principal.attributes), allowed, principal.invalid_attributes)
                if actual is not expected:
                    self.fail(f"{match} {items!r} {principal.attributes!r} {allowed!r}: {expected} != {actual}")
                comparisons += 1
                matches += expected

        other = condition(second, "equals", "ok")
        for check in checks:
            item = condition(first, *check)
            compare("all", [item], samples)
            compare("all", [item, other], samples)
            compare("any", [item, other], samples)

        rng = random.Random(2468)
        keys = [first, second, "user", "n", "q_", "_private", "int", "in", "true", "x.y.z"]
        for _ in range(150):
            mode = rng.choice(["all", "any"])
            items = [condition(rng.choice(keys), *rng.choice(checks)) for _ in range(rng.randint(1, 16))]
            examples = [
                (profile({k: rng.choice(facts) for k in keys if rng.random() < 0.75}), frozenset(keys))
                for _ in range(16)
            ]
            compare(mode, items, examples)

        longest = ["X" * 252 + f"{index:04d}" for index in range(64)]
        compare("all", [condition("user", "in", *longest) for _ in range(16)], [
            (profile({"user": value}), frozenset({"user"})) for value in [longest[-1], "other"]
        ])
        self.assertEqual((comparisons, matches), (73_394, 2_681))
