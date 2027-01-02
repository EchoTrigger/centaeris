import random
from itertools import product
from unittest import TestCase

from jsonschema import Draft202012Validator
from pydantic import ValidationError

from .identity_cel import evaluate_batch
from .identity_cel_contract import CelBatch
from .identity_contract import VerifiedIdentity, attribute_value
from .identity_mapping import GroupConditions


# Frozen pre-CEL oracle for the existing, bounded basic-condition contract.
def schema_fragment(item):
    if item.operator == "equals":
        constraint = {"const": item.values[0]}
    elif item.operator == "in":
        constraint = {"enum": item.values}
    elif item.operator == "contains":
        constraint = {"type": "array", "contains": {"const": item.values[0]}}
    else:
        return {"required": [item.attribute]}
    return {"required": [item.attribute], "properties": {item.attribute: constraint}}


def legacy_matches(rule, principal, allowed) -> bool:
    fields = rule.attributes
    if not fields <= allowed or fields & principal.invalid_attributes:
        return False
    # Only generate a closed set of JSON Schema keywords. Never accept a schema from a request.
    keyword = "allOf" if rule.match == "all" else "anyOf"
    validator = Draft202012Validator({keyword: [schema_fragment(item) for item in rule.conditions]})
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


def cel_matches(snapshot, principal, allowed):
    attributes = tuple(pair for pair in principal.attributes if pair[0] in allowed)
    batch = CelBatch((snapshot,), attributes, allowed, "v1", principal.invalid_attributes & allowed)
    result, = evaluate_batch(batch)
    return result


class BasicGroupRuleTests(TestCase):
    def test_length_is_not_a_basic_operator(self):
        with self.assertRaises(ValidationError):
            GroupConditions(match="all", conditions=[condition("user", "lengthAtMost", 8)])

    def test_any_skips_missing_but_cannot_hide_invalid_or_disallowed_fields(self):
        rule = GroupConditions(match="any", conditions=[
            condition("dept", "equals", "A"), condition("user", "equals", "00000001"),
        ]).model_dump_json().encode()
        allowed = frozenset({"dept", "user"})
        attrs = {"dept": "A"}
        self.assertTrue(cel_matches(rule, profile(attrs), allowed))
        self.assertTrue(cel_matches(rule, profile({**attrs, "user": 123}), allowed))
        self.assertFalse(cel_matches(rule, profile({**attrs, "user": False}), allowed))
        self.assertFalse(cel_matches(rule, profile(attrs), frozenset({"dept"})))

    def test_out_of_range_elements_do_not_mutate_the_input_or_hide_siblings(self):
        raw = {"ids": [2**70, 7], "code": -(2**70)}
        rule = GroupConditions(match="all", conditions=[condition("ids", "contains", 7), condition("code", "exists")])
        principal = profile(raw)
        self.assertTrue(cel_matches(rule.model_dump_json().encode(), principal, frozenset(raw)))
        self.assertEqual(dict(principal.attributes), {"ids": (2**70, 7), "code": -(2**70)})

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
            rule = GroupConditions(match=match, conditions=items)
            snapshot = rule.model_dump_json().encode()
            for principal, allowed in examples:
                expected = legacy_matches(rule, principal, allowed)
                actual = cel_matches(snapshot, principal, allowed)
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
