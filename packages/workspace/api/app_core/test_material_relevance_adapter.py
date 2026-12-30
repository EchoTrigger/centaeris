import asyncio
import hmac
from base64 import urlsafe_b64decode
import json
import time
from unittest.mock import Mock, patch

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.test import SimpleTestCase, override_settings

from .material_contract import KnowledgeError

from .model_adapter import common, material_relevance as adapter


class _Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def _response(payload, **kwargs):
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return httpx.Response(200, stream=_Stream([data]), **kwargs)


@override_settings(RUNTIME_URL="http://runtime.invalid", INTERNAL_API_TOKEN="internal-test",
                   AGENT_RUN_AUTHORIZATION_SIGNING_KEY="test-grant-key")
class PassageScoringTests(SimpleTestCase):
    def setUp(self):
        self.grant = adapter.DispatchGrant("private-token", {
            "kind": "run", "workspaceId": "private-workspace", "membershipId": "private-membership",
            "agentRunId": "private-run", "revision": 3, "providerId": "test-provider",
            "authorizationDigest": "private-digest", "leaseOwner": "private-owner",
            "subagentJobId": None, "subagentLeaseOwner": None, "materialCallRef": "private-call",
            "credentialId": "private-credential", "credentialVersion": 2,
            "credentialTemplateId": "test-template", "credentialApiBase": "https://provider.invalid/v1",
        })
        self.assertNotIn("private-", repr(self.grant))
        self.authorize = Mock(return_value=self.grant)
        self.args = dict(
            endpoint="https://provider.invalid/v1/systemone", model="test-model",
            query="private-query", passages=["private-text"], authorize=self.authorize,
        )
        self.connection = Mock(connection=object(), in_atomic_block=False)
        self.connection.get_autocommit.return_value = True
        self.enterContext(patch.object(common, "connection", self.connection))
        self.transport = Mock()
        self.prepared = []
        client = httpx.AsyncClient
        self.client = self.enterContext(patch.object(
            httpx, "AsyncClient",
            side_effect=lambda **kwargs: client(transport=httpx.MockTransport(self.runtime), **kwargs),
        ))
        self.payload = {
            "schema": "runtime.material_rerank.result.v1", "model": "test-model",
            "scores": {"c0": 0.5}, "inputTokens": 108, "outputTokens": 12,
        }

    def runtime(self, request):
        self.assertEqual(request.headers["x-internal-token"], "internal-test")
        self.assertNotIn("authorization", request.headers)
        self.assertNotIn(b"private-", request.content)
        sealed = json.loads(request.content)
        self.assertEqual(set(sealed), {"schema", "nonce", "ciphertext"})
        self.assertEqual(sealed["schema"], "workspace.material_rerank.sealed.v1")
        schema = sealed["schema"].encode()
        key = hmac.digest(b"test-grant-key", schema, "sha256")
        decrypted = AESGCM(key).decrypt(
            urlsafe_b64decode(sealed["nonce"]), urlsafe_b64decode(sealed["ciphertext"]), schema,
        )
        grant = json.loads(decrypted)
        if request.url.path.endswith("/prepare"):
            self.assertEqual(str(request.url), "http://runtime.invalid/internal/material-rerank/prepare")
            self.assertEqual(set(grant), {"endpoint", "body", "issuedAtMs", "deadlineMs"})
            self.assertEqual(grant["endpoint"], self.args["endpoint"])
            self.assertTrue(0 < grant["deadlineMs"] - grant["issuedAtMs"] <= 8000)
            self.assertLessEqual(len(grant["body"].encode()), 96 * 1024)
            self.prepared.append((sealed["nonce"], grant))
            return _response({"schema": "runtime.material_rerank.ready.v1", "challenge": "A" * 32,
                              "requestNonce": sealed["nonce"]})
        self.assertEqual(str(request.url), "http://runtime.invalid/internal/material-rerank")
        nonce, batch = self.prepared[-1]
        self.assertEqual(set(grant), {
            "challenge", "requestNonce", "bearerToken", "authority", "issuedAtMs", "deadlineMs",
        })
        self.assertEqual(grant["authority"], self.grant.authority)
        self.assertEqual(grant["bearerToken"], "private-token")
        self.assertEqual(grant["requestNonce"], nonce)
        self.assertEqual(grant["challenge"], "A" * 32)
        self.assertEqual(grant["deadlineMs"], batch["deadlineMs"])
        return self.transport(request)

    def batch(self):
        return json.loads(self.prepared[-1][1]["body"])

    def score(self, **changes):
        return adapter.score_passages(**(self.args | changes))

    def test_web_batches_use_native_scores_with_late_authorization(self):
        self.authorize.return_value = adapter.DispatchGrant(self.grant.token, self.grant.authority, via_worker=True)
        sent = []

        def worker(operation, timeout, prepare):
            self.assertEqual(operation, "rerank")
            self.assertTrue(0 < timeout <= 8)
            payload = prepare()
            self.assertEqual(set(payload), {"baseUrl", "apiKey", "body", "issuedAtMs"})
            self.assertEqual(payload["apiKey"], self.grant.token)
            self.assertEqual(payload["baseUrl"], self.args["endpoint"])
            self.assertEqual(self.connection.close.call_count, self.authorize.call_count)
            batch = json.loads(payload["body"])
            sent.extend(json.loads(batch["state"])["candidates"])
            return {"body": json.dumps({
                "model": batch["model"], "usage": {"input_tokens": 7, "completion_tokens": 0},
                "answers": {ref: {"type": "noul", "noul": int(ref[1:]) / 4}
                            for ref in reversed(batch["questions"])},
            })}

        passages = ["漢" * 10500 + str(i) for i in range(4)]
        with patch("app_core.model_background._call", side_effect=worker) as call, self.assertLogs(
            adapter.logger, level="INFO"
        ) as observed:
            self.assertEqual(self.score(passages=passages), [0, .25, .5, .75])
        self.assertGreater(call.call_count, 1)
        self.assertEqual(self.authorize.call_count, call.call_count * 2)
        self.assertEqual(sent, [{"ref": f"c{i}", "text": text} for i, text in enumerate(passages)])
        self.assertIn("code=ok input_tokens=7 output_tokens=0", observed.output[0])
        self.assertNotIn("private-", str(observed.output))
        self.client.assert_not_called()

    def test_web_revoked_during_worker_start_never_releases_credentials(self):
        initial = adapter.DispatchGrant(self.grant.token, self.grant.authority, via_worker=True)
        self.authorize.side_effect = [initial, adapter.DispatchGrant(
            self.grant.token, self.grant.authority | {"credentialVersion": 3}, via_worker=True,
        )]

        def worker(operation, timeout, prepare):
            prepare()
            self.fail("revoked credential sent")

        with patch("app_core.model_background._call", side_effect=worker), self.assertRaisesRegex(
            KnowledgeError, "material_search_refresh_required"
        ):
            self.score()
        self.client.assert_not_called()

    def test_web_invalid_and_partial_results_do_not_change_bm25_order(self):
        self.authorize.return_value = adapter.DispatchGrant(self.grant.token, self.grant.authority, via_worker=True)
        answer = {"type": "noul", "noul": .7}
        valid = {"model": "test-model", "answers": {"c0": answer}}
        first = json.dumps(valid)
        invalid = [
            first.replace('"c0":', '"c0":{}, "c0":'), "{}",
            json.dumps(valid | {"model": "wrong"}), json.dumps(valid | {"unexpected": True}),
            json.dumps(valid | {"answers": {"c0": answer, "c1": answer}}),
            *[json.dumps(valid | {"answers": {"c0": item}}) for item in [
                answer | {"type": "choice"}, answer | {"extra": 1}, answer | {"noul": True},
                answer | {"noul": 1.1}, answer | {"noul": float("nan")},
            ]],
        ]
        with patch.object(adapter, "rerank", side_effect=invalid) as worker:
            for _ in invalid:
                self.assertIsNone(self.score())
            self.assertEqual(worker.call_count, len(invalid))
        with patch.object(adapter, "rerank", side_effect=[first, TimeoutError]) as worker:
            self.assertIsNone(self.score(passages=["漢" * 20000] * 2))
            self.assertEqual(worker.call_count, 2)
        self.client.assert_not_called()

    def test_native_questions_dispatch_after_release_and_restore_order(self):
        passages = [f"private-text{i} 的资料" for i in range(11)]

        def respond(request):
            self.assertEqual(self.authorize.call_count, 2)
            self.assertEqual(self.connection.close.call_count, 2)
            self.assertEqual(request.method, "POST")
            value = self.batch()
            self.assertEqual(set(value), {"model", "state", "questions"})
            self.assertEqual(value["model"], "test-model")
            self.assertEqual(json.loads(value["state"]), {
                "query": "private-query",
                "candidates": [{"ref": f"c{i}", "text": t} for i, t in enumerate(passages)],
            })
            self.assertEqual(set(value["questions"]), {f"c{i}" for i in range(11)})
            for ref, question in value["questions"].items():
                self.assertEqual(question["type"], "noul")
                self.assertEqual(question["instructions"]["candidateRef"], ref)
                self.assertEqual(set(question["criteria"]), {"true", "false"})
            return _response(self.payload | {"scores": {f"c{i}": i/10 for i in reversed(range(11))}})

        self.transport.side_effect = respond
        with self.assertLogs(adapter.logger, level="INFO") as observed:
            self.assertEqual(self.score(passages=passages), [i/10 for i in range(11)])
        self.assertIn("code=ok input_tokens=108 output_tokens=12 elapsed_ms=", observed.output[0])
        self.assertNotIn("private-", str(observed.output))
        self.client.assert_called_once()
        self.assertFalse(self.client.call_args.kwargs["follow_redirects"])
        self.assertFalse(self.client.call_args.kwargs["trust_env"])
        self.transport.assert_called_once()

    def test_probe_uses_only_the_fixed_sample_and_regular_questions(self):
        self.grant = adapter.DispatchGrant("private-token", self.grant.authority | {
            "kind": "probe", "agentRunId": None, "revision": 0, "credentialId": None,
            "authorizationDigest": None, "leaseOwner": None, "materialCallRef": None,
            "credentialVersion": None, "credentialTemplateId": None, "credentialApiBase": None,
        })
        self.authorize.return_value = self.grant
        self.transport.return_value = _response(self.payload | {"scores": {"c0": 1, "c1": 0}})
        self.assertEqual(self.score(**adapter.probe_inputs()), [1, 0])
        self.assertEqual(json.loads(self.batch()["state"]), {
            "query": "Which fruit is yellow?",
            "candidates": [
                {"ref": "c0", "text": "A ripe banana is yellow."},
                {"ref": "c1", "text": "Grass is green."},
            ],
        })
        self.assertEqual(set(self.batch()["questions"]), {"c0", "c1"})

    def test_authorization_exceptions_propagate_before_io(self):
        self.authorize.side_effect = ValueError("permission denied")
        with self.assertRaisesRegex(ValueError, "permission denied"):
            self.score()
        self.connection.close.assert_called_once_with()
        self.client.assert_not_called()

    def test_full_passages_batch_by_encoded_size_or_context_and_keep_global_order(self):
        for text in ('"' * 10000, "é" * 10000):
            with self.subTest(unit=text[0]):
                passages = [text + str(i) for i in range(4)]
                seen = []

                def respond(request):
                    batch = json.loads(self.batch()["state"])["candidates"]
                    seen.extend(row["text"] for row in batch)
                    return _response(self.payload | {"scores": {
                        row["ref"]: int(row["text"][-1]) / 4 for row in reversed(batch)
                    }})

                self.authorize.reset_mock()
                self.transport.reset_mock()
                self.transport.side_effect = respond
                self.assertEqual(self.score(passages=passages), [0, 0.25, 0.5, 0.75])
                self.assertEqual(seen, passages)
                self.assertGreater(self.transport.call_count, 1)
                self.assertEqual(self.authorize.call_count, 2 * self.transport.call_count)

    def test_oversized_later_passage_prevents_any_dispatch(self):
        self.assertIsNone(self.score(passages=["a" * 30000, "漢" * 40000]))
        self.authorize.assert_not_called()
        self.transport.assert_not_called()

    def test_unavailable_and_legacy_grants_do_not_prepare_or_release_a_secret(self):
        self.assertNotIn("private-token", repr(self.grant))
        self.authorize.return_value = None
        self.assertIsNone(self.score())
        for invalid in ("private-token", adapter.DispatchGrant("", self.grant.authority),
                        adapter.DispatchGrant("private-token", {})):
            self.authorize.return_value = invalid
            with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
                self.score()
        self.client.assert_not_called()

    def test_authority_lost_after_preparation_blocks_final_request(self):
        revoked_grants = (
            adapter.DispatchGrant("changed-token", self.grant.authority),
            adapter.DispatchGrant(self.grant.token, self.grant.authority | {"revision": 4}),
            adapter.DispatchGrant(self.grant.token, self.grant.authority | {"credentialVersion": 3}),
            adapter.DispatchGrant(self.grant.token, self.grant.authority | {"leaseOwner": "different-owner"}),
            adapter.DispatchGrant(self.grant.token, self.grant.authority | {"materialCallRef": "different-call"}),
            "private-token", None, KnowledgeError("material_search_refresh_required"),
        )
        for revoked in revoked_grants:
            self.authorize.side_effect = [self.grant, revoked]
            with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
                self.score()
            self.transport.assert_not_called()
        self.assertEqual(len(self.prepared), len(revoked_grants))

    def test_reused_authority_changed_during_preparation_blocks_final_request(self):
        def authorize():
            if self.prepared:
                self.grant.authority["membershipId"] = "replacement"
            return self.grant

        with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
            self.score(authorize=authorize)
        self.transport.assert_not_called()

    def test_mismatched_challenge_does_not_release_secret(self):
        reply = {"schema": "runtime.material_rerank.ready.v1", "challenge": "A" * 32,
                 "requestNonce": "wrong"}
        with patch.object(adapter, "_post", return_value=(200, json.dumps(reply).encode())) as post:
            with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
                self.score()
            post.assert_awaited_once()
        self.authorize.assert_called_once_with()

    def test_batches_share_one_deadline_and_discard_partial_scores(self):
        clock = Mock(wraps=time)
        clock.monotonic.return_value = 20
        budgets = []

        async def reply(client, suffix, sealed, remaining):
            budgets.append(remaining)
            clock.monotonic.return_value += 2
            if suffix:
                return 200, json.dumps({"schema": "runtime.material_rerank.ready.v1",
                                        "challenge": "A" * 32, "requestNonce": sealed["nonce"]}).encode()
            return 200, json.dumps(self.payload).encode()

        with patch.object(adapter, "time", clock), patch.object(adapter, "_post", reply):
            self.assertIsNone(self.score(passages=["é" * 20000] * 3))
        self.assertEqual(budgets, [8, 6, 4, 2])
        self.assertEqual(self.authorize.call_count, 4)

    def test_invalid_request_does_not_request_credentials(self):
        for url in (
            "/path", "http://provider.invalid", "https://user@provider.invalid",
            "https://provider.invalid/?secret", "https://provider.invalid/#fragment",
            "https://provider.invalid:65536", "https://provider.invalid\\other",
        ):
            with self.subTest(url=url):
                self.assertIsNone(self.score(endpoint=url))
        self.assertIsNone(self.score(model=" "))
        self.assertIsNone(self.score(passages=[]))
        self.assertIsNone(self.score(passages=["x"] * 51))
        self.assertIsNone(self.score(passages=["大" * 40000]))
        self.authorize.assert_not_called()
        self.client.assert_not_called()

    def test_runtime_rejection_is_not_a_ranking_fallback(self):
        for status in (401, 403, 409):
            self.transport.return_value = httpx.Response(status)
            with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
                self.score()

    def test_invalid_runtime_response_discards_all_answers(self):
        for payload in (
            b"not json", b"\xff", [], {},
            json.dumps(self.payload).replace('"c0": 0.5', '"c0": 0, "c0": 1').encode(),
            self.payload | {"unknown": 1}, self.payload | {"model": "mismatch"},
            self.payload | {"scores": {}}, self.payload | {"scores": {"c1": 0.5}},
            self.payload | {"scores": {"c0": 0, "c1": 1}},
            self.payload | {"schema": "runtime.material_rerank.result.v2"},
            self.payload | {"inputTokens": "private-data"},
        ):
            with self.subTest(payload=payload):
                self.transport.return_value = _response(payload)
                self.assertIsNone(self.score())
        for answer in ({}, None, "1", True, -0.01, 1.1, float("nan"), float("inf")):
            with self.subTest(answer=answer):
                self.transport.return_value = _response(self.payload | {"scores": {"c0": 1, "c1": answer}})
                self.assertIsNone(self.score(passages=["first", "second"]))

    def test_redirect_transport_and_provider_errors_are_redacted_without_retry(self):
        with self.assertLogs(adapter.logger, level="INFO") as observed:
            self.transport.return_value = httpx.Response(302, headers={"location": "https://other.invalid/"})
            self.assertIsNone(self.score())
            self.transport.return_value = httpx.Response(503, text="private-error")
            self.assertIsNone(self.score())
            self.transport.return_value = _response({
                "answers": {}, "usage": {"input_tokens": "private-usage", "output_tokens": False},
            })
            self.assertIsNone(self.score())
            self.transport.side_effect = httpx.ReadError("private-token")
            self.assertIsNone(self.score())
        self.assertEqual(self.transport.call_count, 4)
        self.assertNotIn("private-", str(observed.output))
        self.assertIn("input_tokens=None output_tokens=None", observed.output[2])

    def test_stream_size_limit_aborts_at_first_excess_byte(self):
        def chunks():
            yield b" " * adapter._MAX_RESPONSE_BYTES
            yield b" "
            self.fail("read past the response limit")

        self.transport.return_value = httpx.Response(200, stream=_Stream(chunks()))
        self.assertIsNone(self.score())
        self.transport.return_value = _response(self.payload, headers={"content-encoding": "gzip"})
        self.assertIsNone(self.score())

    def test_single_deadline_bounds_continuous_trickle(self):
        class Trickle(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(100):
                    await asyncio.sleep(0.02)
                    yield b" "

        self.transport.return_value = httpx.Response(200, stream=Trickle())
        start = time.monotonic()
        with patch.object(adapter, "_TIMEOUT_SECONDS", 0.1), self.assertLogs(adapter.logger, level="INFO") as observed:
            self.assertIsNone(self.score())
        self.assertIn("code=timeout", observed.output[0])
        self.assertLess(time.monotonic() - start, 1)
        self.transport.assert_called_once()
