"""Exercise opt-in passage scoring through authenticated material tool calls."""
import json
import os
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, TestCase, override_settings

from . import material_rerank, test_shared_material_retrieval as shared
from .credentials import decrypt_credential_secret, encrypt_credential_secret
from .material_rerank_config import DecisionBinding, material_rerank_config
from .model_adapter.material_relevance import score_passages
from .material_contract import KnowledgeError, sha256_bytes
from .material_term_index import build_term_index
from .models import KnowledgeSegment, MaterialEvidenceReceipt, ModelConfig, ModelProvider, ProviderCredential, SourceObject, Workspace


CATALOG = json.loads((Path(__file__).resolve().parents[3] /
                      "model-catalog/centaeris_model_catalog/catalog.json").read_text(encoding="utf-8"))
BASE = "https://api.commandcode.ai/provider/v1"
MODEL = "typesafe/jev-1.14.0"
GOAT = "command-code-goat.default"


class DecisionConfigurationTests(SimpleTestCase):
    def test_explicit_workspace_key_or_provider_required(self):
        dedicated = {"providerId": GOAT, "model": MODEL, "apiKey": "private-token"}
        stored = {"providerId": GOAT, "model": MODEL, "credentialProviderId": "provider"}
        self.assertEqual(material_rerank_config("", bm25=False), {})
        config = material_rerank_config(json.dumps({"a": dedicated, "b": stored}), bm25=True)
        self.assertEqual(config["a"].api_key, "private-token")
        self.assertNotIn("private-token", repr(config))
        self.assertEqual(config["b"].credential_provider_id, "provider")
        for raw in ("[", "[]", '{"a": {}, "a": {}}', *(
            json.dumps({"a": route}) for route in (
                {}, dedicated | stored, dict(stored, endpoint=BASE), dict(dedicated, apiKey=" "),
            )
        )):
            with self.assertRaisesRegex(RuntimeError, "MATERIAL_RERANK_CONFIG"):
                material_rerank_config(raw, bm25=True)
        with self.assertRaisesRegex(RuntimeError, "BM25"):
            material_rerank_config(json.dumps({"a": dedicated}), bm25=False)


@override_settings(MATERIAL_BM25_ENABLED=True)
class MaterialRerankTests(TestCase):
    def setUp(self):
        fixture = self.fixture = shared.SharedMaterialRetrievalTests()
        fixture.setUp()
        provider = ModelProvider.objects.create(
            workspace=fixture.workspace, displayName="Writer", api="openai-completions", apiBase="https://writer.example.org",
        )
        fixture.model = ModelConfig.objects.create(provider=provider, displayName="Writer", modelName="writer")
        fixture.run = fixture.shared_run(fixture.source, personal=False)
        fixture.run.status = "running"
        fixture.run.save(update_fields=["status"])
        self.provider = ModelProvider.objects.create(
            workspace=fixture.workspace, displayName="Reranker", template_id="command_code_goat",
            api="openai-completions", apiBase=BASE,
        )
        self.credential = ProviderCredential.objects.create(
            provider=self.provider, displayName="Rank", encryptedSecret=encrypt_credential_secret("test"),
            createdBy=fixture.user, updatedBy=fixture.user,
        )
        self.binding = DecisionBinding(GOAT, MODEL, credential_provider_id=self.provider.pk)
        self.enterContext(override_settings(MATERIAL_RERANK_CONFIG={fixture.workspace.pk: self.binding}))
        self.catalog = self.enterContext(patch.object(material_rerank, "request_model_catalog", return_value=CATALOG))
        self.reserve = self.enterContext(patch.object(material_rerank, "reserve_dispatch"))
        self.lease = self.enterContext(patch.object(material_rerank, "has_execution_lease", return_value=True))
        self.secret = self.enterContext(patch.object(material_rerank, "decrypt_credential_secret", wraps=decrypt_credential_secret))
        self.score = self.enterContext(patch.object(material_rerank, "score_passages", side_effect=self.reverse))

    def reverse(self, *, endpoint, model, query, passages, authorize, started_at):
        self.assertEqual((endpoint, model, query), (BASE + "/systemone", MODEL, "ledger"))
        self.assertEqual(authorize(), "test")
        return [i / len(passages) for i in range(len(passages))]

    def index(self, name, text, source=None):
        owner = self.fixture.file(name, text, source=source)
        segment = self.fixture.index(owner, text).segments.get()
        build_term_index([segment])
        return segment

    def search(self, **args):
        return self.fixture.tool("search_materials", args or {"query": "ledger"}, save=True)[0]

    def test_only_first_fifty_authorized_candidates_scored_once_across_pages_and_replay(self):
        segments = [self.index(f"{i}.txt", f"ledger {i:02d}") for i in range(53)]
        other = self.fixture.new_source("Not selected")
        self.fixture.grant_source(other)
        self.index("excluded.txt", "ledger " * 30, source=other)
        # Equal scores and timestamps give an unambiguous BM25 order by segment id.
        owners = SourceObject.objects.filter(source=self.fixture.source)
        owners.update(updatedAt=owners.earliest("updatedAt").updatedAt)
        segments.sort(key=lambda s: s.pk)
        args = {"query": "ledger", "limit": 20}
        first, call = self.fixture.tool("search_materials", args, save=True)
        self.assertEqual(self.score.call_args.kwargs["passages"], [s.boundedText for s in segments[:50]])
        self.assertEqual(len(first["hits"]), 8)
        self.assertEqual(len(MaterialEvidenceReceipt.objects.get(pk=first["receiptId"]).evidence), 8)
        replay, _ = self.fixture.tool("search_materials", args, call_id=call)
        self.assertEqual(replay, first)
        hits = list(first["hits"])
        cursor = first["page"]["nextCursor"]
        while cursor:
            page = self.search(cursor=cursor)
            self.assertTrue(page["hits"])
            self.assertLessEqual(len(page["hits"]), 8)
            hits.extend(page["hits"])
            self.assertLessEqual(len(hits), len(segments))
            cursor = page["page"]["nextCursor"]
        expected = segments[:50][::-1] + segments[50:]
        self.assertEqual([hit["segmentId"] for hit in hits], [s.pk for s in expected])
        self.score.assert_called_once()

    def test_excerpt_limit_is_utf8_safe_and_receipt_covers_only_delivered_bytes(self):
        text = "ledger " + "青" * 400
        self.index("long.txt", text)
        self.index("short.txt", "ledger")
        page = self.search(query="ledger", limit=1)
        excerpt = text.encode()[:900].decode(errors="ignore")
        self.assertIn(excerpt, self.score.call_args.kwargs["passages"])
        hit, = page["hits"]
        self.assertEqual(hit["content"], excerpt)
        evidence, = MaterialEvidenceReceipt.objects.get(pk=page["receiptId"]).evidence
        self.assertEqual(evidence["evidenceSha256"], sha256_bytes(excerpt.encode()))
        self.assertEqual(evidence["locator"]["endByte"], len(excerpt.encode()))
        read, _ = self.fixture.tool("read_material", hit["readMaterial"])
        self.assertEqual(read["items"][0]["content"], text)

    def test_recent_unbound_and_other_provider_never_dispatch(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.assertEqual(len(self.search(query="ledger", ranking="recent")["hits"]), 2)
        unbound, _ = self.fixture.tool("search_materials", {"query": "ledger"})
        with override_settings(MATERIAL_RERANK_CONFIG={"other": self.binding}):
            self.assertEqual(self.search()["hits"], unbound["hits"])
        self.score.assert_not_called()
        self.secret.assert_not_called()

    def test_dedicated_routes_use_catalog_endpoint_and_never_read_chat_key(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        for route in CATALOG["decisionModels"]:
            binding = DecisionBinding(route["providerId"], route["model"], api_key="isolated")
            with self.subTest(route=route["providerId"]), override_settings(
                MATERIAL_RERANK_CONFIG={self.fixture.workspace.pk: binding}
            ):
                self.score.side_effect = score_passages
                with patch("app_core.model_adapter.material_relevance._post", return_value=(503, None)) as post:
                    self.assertEqual(len(self.search()["hits"]), 2)
                    url, token, body, _ = post.call_args.args
                    self.assertEqual(str(url), route["endpoint"])
                    self.assertEqual(token, "isolated")
                    self.assertEqual(json.loads(body)["model"], route["model"])
        self.secret.assert_not_called()

    def test_cross_workspace_and_wrong_template_never_release_credentials(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        baseline, _ = self.fixture.tool("search_materials", {"query": "ledger"})
        other = Workspace.objects.create(name="Other", createdBy=self.fixture.user)
        for change in ({"workspace_id": other.pk}, {"template_id": "opencode_zen_go"}, {"apiBase": "https://wrong.example.org"},
                       {"enabled": False}, {"workspace_id": None}):
            with self.subTest(change=change):
                ModelProvider.objects.filter(pk=self.provider.pk).update(**change)
                self.assertEqual(self.search()["hits"], baseline["hits"])
                self.provider.save()
        self.secret.assert_not_called()
        self.score.assert_not_called()

    def test_key_rotation_during_lookup_stops_dispatch(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")

        def rotate(encrypted):
            ProviderCredential.objects.filter(pk=self.credential.pk).update(version=2)
            return decrypt_credential_secret(encrypted)

        self.secret.side_effect = rotate
        self.score.side_effect = score_passages
        with patch("app_core.model_adapter.material_relevance._post") as post:
            with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
                self.search()
            self.secret.assert_called_once()
            post.assert_not_called()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_catalog_failure_or_unknown_route_does_not_dispatch(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.catalog.side_effect = [TimeoutError(), {"providers": []}, {"decisionModels": []}]
        for _ in range(3):
            self.assertEqual(len(self.search()["hits"]), 2)
        self.secret.assert_not_called()
        self.score.assert_not_called()

    def test_timeout_keeps_bm25_order_without_retry(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        baseline, _ = self.fixture.tool("search_materials", {"query": "ledger"})
        self.score.side_effect = score_passages
        with patch("app_core.model_adapter.material_relevance._post", side_effect=TimeoutError()) as post:
            self.assertEqual(self.search()["hits"], baseline["hits"])
            post.assert_awaited_once()
            self.assertEqual(post.call_args.args[1], "test")

    def test_unavailable_scores_keep_bm25_order_across_pages(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        baseline, _ = self.fixture.tool("search_materials", {"query": "ledger"})

        def unavailable(**request):
            request["authorize"]()
            return None

        self.score.side_effect = unavailable
        first = self.search(query="ledger", limit=1)
        second = self.search(cursor=first["page"]["nextCursor"])
        self.assertEqual(first["hits"] + second["hits"], baseline["hits"])
        self.score.assert_called_once()

    def test_revoked_grant_during_reservation_prevents_dedicated_dispatch(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.reserve.side_effect = lambda _: self.fixture.grant.delete()
        self.score.side_effect = score_passages
        binding = DecisionBinding(GOAT, MODEL, api_key="isolated")
        with override_settings(MATERIAL_RERANK_CONFIG={self.fixture.workspace.pk: binding}), patch(
            "app_core.model_adapter.material_relevance._post"
        ) as post:
            with self.assertRaises(KnowledgeError):
                self.search()
            self.reserve.assert_called_once()
            post.assert_not_called()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_catalog_timeout_cannot_deliver_after_lease_expires(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")

        def timeout(**kwargs):
            self.lease.return_value = False
            raise TimeoutError

        self.catalog.side_effect = timeout
        with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
            self.search()
        self.score.assert_not_called()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_expired_execution_lease_cannot_release_credentials(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.lease.return_value = False
        with self.assertRaises(KnowledgeError):
            self.search()
        self.secret.assert_not_called()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_grant_revoked_before_dispatch_blocks_request_and_receipt(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")

        def revoke(**request):
            self.fixture.grant.delete()
            request["authorize"]()
            self.fail("Revoked scope reached provider dispatch")

        self.score.side_effect = revoke
        with self.assertRaises(KnowledgeError):
            self.search()
        self.score.assert_called_once()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_revocation_during_credential_lookup_prevents_dispatch(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")

        def revoke(encrypted):
            ModelProvider.objects.filter(pk=self.provider.pk).update(enabled=False)
            return "test"

        def dispatch(**request):
            request["authorize"]()
            self.fail("Disabled provider reached dispatch")

        self.secret.side_effect = revoke
        self.score.side_effect = dispatch
        with self.assertRaises(KnowledgeError):
            self.search()
        self.secret.assert_called_once()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_overlapping_dispatch_rejected_before_credential_lookup(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.reserve.side_effect = KnowledgeError("material_search_dispatch_conflict")
        with self.assertRaisesRegex(KnowledgeError, "material_search_dispatch_conflict"):
            self.search()
        self.secret.assert_not_called()

    def test_changed_locator_invalidates_signed_ranking_before_continuation(self):
        segment = self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        page = self.search(query="ledger", limit=1)
        KnowledgeSegment.objects.filter(pk=segment.pk).update(locator={**segment.locator, "startByte": 1})
        with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
            self.search(cursor=page["page"]["nextCursor"])
        self.score.assert_called_once()

    def test_changed_bytes_during_scoring_prevent_fallback_delivery(self):
        segment = self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")

        def corrupt(**request):
            request["authorize"]()
            KnowledgeSegment.objects.filter(pk=segment.pk).update(boundedText="ledger edited")
            return None

        self.score.side_effect = corrupt
        with self.assertRaises(KnowledgeError):
            self.search()
        self.score.assert_called_once()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())


class MaterialDispatchTests(TestCase):
    @skipUnless(os.environ.get("TEST_REASONING_REDIS_URL"), "requires isolated TEST_REASONING_REDIS_URL")
    def test_two_clients_cannot_reserve_the_same_call(self):
        call_pk = "test-" + uuid4().hex
        with override_settings(REDIS_URL=os.environ["TEST_REASONING_REDIS_URL"]):
            material_rerank.reserve_dispatch(call_pk)
            with self.assertRaisesRegex(KnowledgeError, "material_search_dispatch_conflict"):
                material_rerank.reserve_dispatch(call_pk)

    def test_redis_failure_cannot_expose_transport_diagnostics(self):
        with patch.object(material_rerank.redis.Redis, "from_url",
                          side_effect=material_rerank.redis.RedisError("private")):
            with self.assertRaises(KnowledgeError) as error:
                material_rerank.reserve_dispatch("test")
        self.assertEqual(str(error.exception), "material_search_dispatch_unavailable")
        self.assertEqual(error.exception.status, 503)
