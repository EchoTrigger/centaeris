import asyncio
import json
import time
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx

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


class PassageScoringTests(TestCase):
    def setUp(self):
        self.authorize = Mock(return_value="private-token")
        self.args = dict(
            endpoint="https://provider.invalid/v1/systemone", model="test-model",
            query="private-query", passages=["private-text"], authorize=self.authorize,
        )
        self.connection = Mock(connection=object(), in_atomic_block=False)
        self.connection.get_autocommit.return_value = True
        self.enterContext(patch.object(common, "connection", self.connection))
        self.transport = Mock()
        client = httpx.AsyncClient
        self.client = self.enterContext(patch.object(
            httpx, "AsyncClient",
            side_effect=lambda **kwargs: client(transport=httpx.MockTransport(self.transport), **kwargs),
        ))
        self.answer = {"type": "noul", "noul": 0.5}
        self.payload = {"model": "test-model", "answers": {"c0": self.answer}}

    def score(self, **changes):
        return adapter.score_passages(**(self.args | changes))

    def test_native_questions_dispatch_after_release_and_restore_order(self):
        passages = [f"private-text{i} 的资料" for i in range(11)]

        def respond(request):
            self.authorize.assert_called_once_with()
            self.connection.close.assert_called_once_with()
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), "https://provider.invalid/v1/systemone")
            self.assertEqual(request.headers["authorization"], "Bearer private-token")
            self.assertTrue(request.headers["x-request-id"])
            value = json.loads(request.content)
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
            return _response({
                "model": "test-model", "id": "private-id",
                "answers": {f"c{i}": {"type": "noul", "noul": i/10} for i in reversed(range(11))},
                "usage": {"input_tokens": 108, "output_tokens": 12, "detail": "private-data"},
            })

        self.transport.side_effect = respond
        with self.assertLogs(adapter.logger, level="INFO") as observed:
            self.assertEqual(self.score(passages=passages), [i/10 for i in range(11)])
        self.assertIn("code=ok input_tokens=108 output_tokens=12 elapsed_ms=", observed.output[0])
        self.assertNotIn("private-", str(observed.output))
        self.assertFalse(self.client.call_args.kwargs["follow_redirects"])
        self.assertFalse(self.client.call_args.kwargs["trust_env"])
        self.transport.assert_called_once()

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
                    self.assertLessEqual(len(request.content), 96 * 1024)
                    value = json.loads(request.content)
                    batch = json.loads(value["state"])["candidates"]
                    seen.extend(row["text"] for row in batch)
                    return _response({"model": "test-model", "answers": {
                        row["ref"]: {"type": "noul", "noul": int(row["text"][-1]) / 4}
                        for row in reversed(batch)
                    }})

                self.authorize.reset_mock()
                self.transport.reset_mock()
                self.transport.side_effect = respond
                self.assertEqual(self.score(passages=passages), [0, 0.25, 0.5, 0.75])
                self.assertEqual(seen, passages)
                self.assertGreater(self.transport.call_count, 1)
                self.assertEqual(self.authorize.call_count, self.transport.call_count)

    def test_oversized_later_passage_prevents_any_dispatch(self):
        self.assertIsNone(self.score(passages=["a" * 30000, "漢" * 40000]))
        self.authorize.assert_not_called()
        self.transport.assert_not_called()

    def test_batches_share_one_deadline_and_discard_partial_scores(self):
        clock = Mock()
        clock.monotonic.return_value = 20
        budgets = []

        async def reply(url, token, body, remaining):
            budgets.append(remaining)
            clock.monotonic.return_value += 5
            answers = {ref: self.answer for ref in json.loads(body)["questions"]}
            return 200, json.dumps({"model": "test-model", "answers": answers}).encode()

        with patch.object(adapter, "time", clock), patch.object(adapter, "_post", reply):
            self.assertIsNone(self.score(passages=["é" * 20000] * 3))
        self.assertEqual(budgets, [8, 3])
        self.assertEqual(self.authorize.call_count, 2)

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

    def test_invalid_provider_response_discards_all_answers(self):
        for payload in (
            b"not json", b"\xff", [], {},
            b'{"model":"test-model","answers":{"c0":{"type":"noul","noul":0,"noul":1}}}',
            self.payload | {"unknown": 1}, self.payload | {"model": "mismatch"},
            self.payload | {"answers": {}}, self.payload | {"answers": {"c1": self.answer}},
            self.payload | {"answers": {"c0": self.answer, "c1": self.answer}},
            self.payload | {"id": 1},
        ):
            with self.subTest(payload=payload):
                self.transport.return_value = _response(payload)
                self.assertIsNone(self.score())
        for answer in (
            {}, None, {"type": "noul"}, self.answer | {"extra": 1},
            self.answer | {"type": "choice"},
            *({"type": "noul", "noul": x} for x in (None, "1", True, -0.01, 1.1, float("nan"), float("inf"))),
        ):
            with self.subTest(answer=answer):
                self.transport.return_value = _response({
                    "model": "test-model", "answers": {"c0": self.answer, "c1": answer}
                })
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
