from dataclasses import replace
import pickle
import sys
from unittest import TestCase, skipUnless

from django.test import RequestFactory, SimpleTestCase, override_settings

from .cas_adapter import CasAdapter
from .identity_cel_contract import CelBatch, CelInvalid
from .identity_cel_worker import CelPool
from .identity_contract import IdentitySource, SsoRejected, VerifiedIdentity
from .identity_mapping import GroupConditions
from .protocol_config import CasProvider
from .test_cas_adapter import cas_server


_BASIC = GroupConditions(match="all", conditions=[
    {"attribute": "user", "operator": "equals", "values": ["00000001"]},
])
_ADVANCED = 'size(attributes["user"]) <= 8'


class GroupEvaluationBatchTests(TestCase):
    def test_batch_captures_basic_conditions_before_the_editor_changes(self):
        condition = _BASIC.model_copy(deep=True)
        principal = VerifiedIdentity("campus", "subject", "", frozenset({"login"}), attributes=(("user", "abc"),))
        source = IdentitySource("campus", "Campus", "cas", "fixture", "fp", "v1", frozenset({"user"}))
        batch = CelBatch.from_identity([condition], principal, source)
        condition.conditions[0].values[0] = "changed"
        self.assertEqual(GroupConditions.model_validate_json(batch.rules[0]), _BASIC)

    def test_reject_ambiguous_or_non_projected_observations_before_dispatch(self):
        single = CelBatch((_BASIC.model_dump_json().encode(),), (("user", "private-marker"),), frozenset({"user"}), "v1")
        self.assertNotIn("private-marker", repr(single))
        for change in (
            {"attributes": single.attributes * 2}, {"allowed": frozenset()},
            {"attributes": (("user", False),)}, {"attributes": (("user", ("bad", 1)),)},
            {"attributes": (("user", "\ud800"),)}, {"invalid": single.allowed},
            {"invalid": frozenset({"private-marker"})}, {"rules": ()},
            {"rules": (_ADVANCED,) * 513}, {"rules": ("x" * 2049,)},
            {"attributes": (("user", "x" * (4 * 1024 * 1024)),)},
        ):
            with self.assertRaises(CelInvalid) as error:
                replace(single, **change)
            self.assertEqual(str(error.exception), "identity_group_batch_invalid")


@skipUnless(sys.platform == "linux", "requires the resource-limited CEL worker")
@override_settings(WEB_ORIGIN="https://workspace.example.test")
class CasGroupEvaluationTests(SimpleTestCase):
    def test_verified_attributes_are_the_only_input_to_both_rule_modes(self):
        factory = RequestFactory()
        service = "https://workspace.example.test/api/sso/campus/callback?state=sample"
        with cas_server() as server, CelPool() as pool:
            for version in ("2.0", "3.0"):
                provider = CasProvider.model_validate({
                    "providerId": "campus", "displayName": "Campus", "casVersion": version, "protocol": "cas",
                    "serverUrl": server.server_url, "allowedAttributes": ["user"],
                }, context={"loopback": True})
                adapter = CasAdapter(provider)

                def verify(user):
                    server.body = (
                        '<cas:serviceResponse xmlns:cas="http://www.yale.edu/tp/cas">'
                        f'<cas:authenticationSuccess><cas:user>{user}</cas:user>'
                        '<cas:attributes><cas:user>shadow</cas:user><cas:secret>secret-marker</cas:secret>'
                        '</cas:attributes></cas:authenticationSuccess></cas:serviceResponse>'
                    ).encode()
                    return adapter.verify(factory.get("/", {"ticket": server.issue(service), "state": "sample"}))

                for user, expected in (
                    ("00000001", (True, True, False)),
                    ("000000001", (False, False, False)),
                    ("A0000001", (False, True, False)),
                ):
                    with self.subTest(version=version, user=user):
                        principal = verify(user)
                        batch = CelBatch.from_identity(
                            (_BASIC, _ADVANCED, 'attributes["user"] == "shadow"'), principal, provider.source,
                        )
                        self.assertEqual(batch.attributes, (("user", user),))
                        data = pickle.dumps(batch)
                        self.assertNotIn(principal.upstream_session_id.encode(), data)
                        self.assertNotIn(b"secret-marker", data)
                        self.assertEqual(pool.evaluate(batch), expected)
                        with self.assertRaises(CelInvalid):
                            CelBatch.from_identity((_BASIC,), replace(principal, provider_id="other"), provider.source)
                with self.assertRaises(SsoRejected):
                    verify("")

    def test_large_valid_rules_are_all_evaluated_in_order_or_fail_together(self):
        choices = ["x" * 252 + f"{i:04d}" for i in range(64)]
        large = GroupConditions(match="all", conditions=[
            {"attribute": "user", "operator": "in", "values": choices} for _ in range(16)
        ])
        principal = VerifiedIdentity(
            "campus", "subject", "", frozenset({"login"}), attributes=(("user", choices[-1]),),
        )
        source = IdentitySource("campus", "Campus", "cas", "fixture", "fp", "v1", frozenset({"user"}))
        batch = CelBatch.from_identity([large] * 16 + [_ADVANCED], principal, source)
        self.assertGreater(len(list(batch.parts())), 1)
        with CelPool() as pool:
            self.assertEqual(pool.evaluate(batch, timeout=4), (True,) * 16 + (False,))
            with self.assertRaises(CelInvalid):
                pool.evaluate(replace(batch, rules=(*batch.rules, "malformed(")), timeout=4)

    def test_invalid_observation_and_empty_result_do_not_reuse_previous_answers(self):
        valid = CelBatch((_BASIC.model_dump_json().encode(), _ADVANCED), (("user", "00000001"),), frozenset({"user"}), "v1")
        with CelPool() as pool:
            self.assertEqual(pool.evaluate(valid), (True, True))
            for batch in (replace(valid, attributes=()), replace(valid, attributes=(), invalid=valid.allowed),
                          replace(valid, attributes=(("user", 1),))):
                self.assertEqual(pool.evaluate(batch), (False, False))
            with self.assertRaises(CelInvalid):
                pool.evaluate(replace(valid, attributes=(), allowed=frozenset(), revision="v2"))
            self.assertEqual(pool.evaluate(valid), (True, True))
