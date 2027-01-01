from unittest import TestCase

from .identity_cel_advanced import compile_advanced


class AdvancedGroupRuleTests(TestCase):
    allowed = frozenset({"user", "org.type", "second-key"})

    def compile(self, source):
        return compile_advanced(source, self.allowed, "campus-v1")

    def test_length_preserves_string_contents_and_counts_code_points(self):
        rule = self.compile('size(attributes["user"]) <= 8')
        self.assertEqual(rule.fields, {"user"})
        for value, expected in [
            ("00000001", True), ("000000001", False), ("A0000001", True),
            ("1234567\U0001f680", True), (" 12345678", False),
            ("", False), (" ", False), ("x\x00", False), ("\ud800", False), (9, False),
            (["01"], False), (True, False), (None, False),
        ]:
            with self.subTest(value=value):
                self.assertIs(rule.evaluate({"user": value}, frozenset()), expected)

    def test_all_referenced_attributes_must_be_valid_even_when_a_branch_is_true(self):
        rule = self.compile('attributes["org.type"] == "staff" || attributes["second-key"] != "guest"')
        self.assertEqual(rule.fields, {"org.type", "second-key"})
        fields = {"org.type": "staff", "second-key": "guest"}
        self.assertTrue(rule.evaluate(fields, frozenset({"user"})))
        self.assertFalse(rule.evaluate(fields, frozenset({"second-key"})))
        self.assertFalse(rule.evaluate({"org.type": "staff"}, frozenset()))
        self.assertFalse(rule.evaluate({**fields, "second-key": 1}, frozenset()))

    def test_string_operations_and_literal_patterns(self):
        rule = self.compile(
            'attributes["user"].startsWith("A") && attributes["user"].endsWith("1")'
            ' && !attributes["user"].contains("X") && attributes["user"].matches("^A[0-9]+$")'
        )
        self.assertTrue(rule.evaluate({"user": "A001"}, frozenset()))
        for value in ("A0Z1", "B001", "A012"):
            self.assertFalse(rule.evaluate({"user": value}, frozenset()))

    def test_a_compiled_rule_does_not_grant_fields_to_another_source(self):
        source = 'attributes["user"] == "001"'
        rule = self.compile(source)
        self.assertTrue(rule.evaluate({"user": "001"}, frozenset()))
        for revision in ("campus-v1", "other-v1"):
            with self.assertRaises(ValueError):
                compile_advanced(source, frozenset({"org.type"}), revision)
        self.assertFalse(rule.evaluate({"user": "002"}, frozenset()))

    def test_budgets_include_constants_and_key_lookups(self):
        clause = 'attributes["user"] == "001"'
        self.compile(clause.ljust(2048))
        with self.assertRaises(ValueError):
            self.compile(clause.ljust(2049))

        # Sixteen five-node comparisons, fifteen ORs and one NOT.
        expression = "!(" + " || ".join([clause] * 16) + ")"
        self.assertFalse(self.compile(expression).evaluate({"user": "001"}, frozenset()))
        with self.assertRaises(ValueError):
            self.compile(expression + " || false")

    def test_reject_unsupported_structure_and_invalid_configuration_without_echo(self):
        for source in (
            'true',
            'attributes["user"]',
            'attributes["user"] == 8',
            'size(attributes["user"]) <=',
            'size(attributes) > 0',
            'attributes == attributes',
            'attributes.user == "001"',
            'attributes["User"] == "001"',
            'attributes["user"] == "001" || attributes["secret"] == "private"',
            'attributes[attributes["user"]] == "staff"',
            'attributes["user"].matches(attributes["org.type"])',
            'attributes["user"].matches("[") || true',
            'attributes["user"] + "0" == "001"',
            'int(attributes["user"]) == 1',
            '["001"].exists(u, u == attributes["user"])',
            'attributes["user"] == "\ud800"',
        ):
            with self.subTest(source=source), self.assertRaises(ValueError) as failure:
                self.compile(source)
            self.assertEqual(str(failure.exception), "identity_group_expression_invalid")
