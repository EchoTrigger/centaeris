"""Exercise opt-in passage scoring through authenticated material tool calls."""
import json
import os
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.utils import timezone
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings

from . import material_rerank, test_shared_material_retrieval as shared
from . import platform_mcp
from .test_quota_dispatch import create_model
from .test_chat_materials import ChatMaterialFixture
from .workspace_run_lease import WorkspaceLeaseLost, cancel_workspace_run
from .workspace_run_lease import claim_workspace_run, guard_workspace_run
from .chat_materials import _access
from .workspace_chat import append_locked
from .credentials import decrypt_credential_secret, encrypt_credential_secret
from .material_rerank_config import material_rerank_config
from .model_adapter import material_relevance as adapter
from .model_adapter.material_relevance import score_passages
from .material_contract import KnowledgeError, sha256_bytes
from .material_search_index import store_search_segments
from .material_segments import build_search_segments
from .models import (
    AgentRun, KnowledgeSegment, MaterialEvidenceReceipt, MaterialProcessor, ModelProvider, ProviderCredential,
    SourceObject, Workspace, WorkspaceGroup, WorkspaceMaterialRanking, WorkspaceModelAccess,
)


CATALOG = json.loads((Path(__file__).resolve().parents[3] /
                      "model-catalog/centaeris_model_catalog/catalog.json").read_text(encoding="utf-8"))
BASE = "https://api.commandcode.ai/provider/v1"
MODEL = "typesafe/jev-1.14.0"
GOAT = "command-code-goat.default"


@override_settings(WORKSPACE_EXECUTOR="worker", MATERIAL_BM25_ENABLED=True)
class WebRankingTests(ChatMaterialFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        text = "Travel tickets."
        self.index(self.file("Tickets.txt", text), text)
        self.binding = WorkspaceMaterialRanking.objects.create(
            workspace=self.workspace, enabled=True, providerId=GOAT, endpoint=BASE + "/systemone",
            model=MODEL, encryptedSecret=encrypt_credential_secret("rank-only"),
        )
        self.reserve = self.enterContext(patch.object(material_rerank, "reserve_dispatch"))
        self.worker = self.enterContext(patch("app_core.model_background._call"))

    def test_only_selected_candidates_are_reranked_and_replay_is_local(self):
        sent = []

        def dispatch(operation, timeout, prepare):
            self.assertEqual(operation, "rerank")
            payload = prepare()
            self.assertEqual(payload["apiKey"], "rank-only")
            self.assertEqual(payload["baseUrl"], self.binding.endpoint)
            batch = json.loads(payload["body"])
            self.assertEqual(batch["model"], MODEL)
            sent.extend(item["text"] for item in json.loads(batch["state"])["candidates"])
            return {"body": json.dumps({"model": MODEL, "answers": {
                "c0": {"type": "noul", "noul": .1}, "c1": {"type": "noul", "noul": .9},
            }})}

        self.worker.side_effect = dispatch
        intent = self.intent()
        answer = self.dispatch.receive(intent)
        self.assertCountEqual(sent, ["Travel limit is 543.", "Travel tickets."])
        self.assertEqual([hit["content"] for hit in json.loads(answer["result"])["hits"]], sent[::-1])
        self.assertEqual(self.dispatch.receive(intent), answer)
        self.worker.assert_called_once()
        self.reserve.assert_called_once()

    def reject_before_send(self, change, error):
        def dispatch(operation, timeout, prepare):
            change()
            prepare()
            self.fail("revoked request obtained the credential")

        self.worker.side_effect = dispatch
        intent = self.intent()
        with self.assertRaises(error):
            self.dispatch.receive(intent)
        self.worker.assert_called_once()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_missing_worker_lease_does_not_use_another_transport(self):
        with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
            material_rerank._score([], "Travel", lambda: (_access(self.run_record), [], 1),
                                   "none", self.workspace.pk)
        self.worker.assert_not_called()
        self.reserve.assert_not_called()

    def test_cancelled_web_run_cannot_dispatch(self):
        self.reject_before_send(lambda: cancel_workspace_run(self.run_record), WorkspaceLeaseLost)

    def test_changed_ranking_cannot_dispatch(self):
        self.reject_before_send(lambda: WorkspaceMaterialRanking.objects.update(enabled=False), KnowledgeError)

    def test_revoked_source_cannot_dispatch(self):
        self.reject_before_send(self.grant.delete, KnowledgeError)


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


@override_settings(MATERIAL_BM25_ENABLED=True, WORKSPACE_EXECUTOR="worker")
class MaterialRerankTests(TestCase):
    def setUp(self):
        fixture = self.fixture = shared.SharedMaterialRetrievalTests()
        fixture.setUp()
        fixture.model = create_model(fixture.workspace)
        self.client.force_login(fixture.user)
        accepted = self.client.post(
            f"/api/workspaces/{fixture.workspace.pk}/sessions/new/messages",
            json.dumps({"operationId": "rerank", "text": "Use selected sources",
                        "modelConfigRef": fixture.model.pk, "sourceIds": [fixture.source.pk]}),
            content_type="application/json",
        )
        self.assertEqual(accepted.status_code, 202, accepted.content)
        run_id = accepted.json()["agentRunId"]
        self.lease = claim_workspace_run(run_id)
        self.assertIsNotNone(self.lease)
        fixture.run = AgentRun.objects.get(pk=run_id)
        fixture.session = fixture.run.session
        MaterialProcessor.objects.update_or_create(name="document", defaults={"specification": fixture.spec})

        def worker_access(context):
            with guard_workspace_run(self.lease) as run:
                self.assertEqual(context.agent_run_id, run.pk)
                self.assertEqual(context.authorization_digest, run.authorization.digest)
                return _access(run, self.lease)

        def worker_event(run, event_type, payload):
            with guard_workspace_run(self.lease) as current:
                self.assertEqual(run.pk, current.pk)
                append_locked(current, (event_type, payload))

        fixture.event = worker_event
        # Reuse the material call recorder, with Worker authorization on every refresh.
        self.enterContext(patch.object(platform_mcp, "authorize_context", side_effect=worker_access))
        self.provider = ModelProvider.objects.create(
            workspace=fixture.workspace, displayName="Reranker", template_id="command_code_goat",
            api="openai-completions", apiBase=BASE,
        )
        self.credential = ProviderCredential.objects.create(
            provider=self.provider, displayName="Rank", encryptedSecret=encrypt_credential_secret("test"),
            createdBy=fixture.user, updatedBy=fixture.user,
        )
        self.binding = WorkspaceMaterialRanking.objects.create(
            workspace=fixture.workspace, enabled=True, providerId=GOAT,
            model=MODEL, credentialProvider=self.provider, endpoint=BASE + "/systemone",
        )
        self.catalog = self.enterContext(patch.object(material_rerank, "request_model_catalog", return_value=CATALOG))
        self.reserve = self.enterContext(patch.object(material_rerank, "reserve_dispatch"))
        self.secret = self.enterContext(patch.object(material_rerank, "decrypt_credential_secret", wraps=decrypt_credential_secret))
        self.score = self.enterContext(patch.object(material_rerank, "score_passages", side_effect=self.reverse))

    def reverse(self, *, endpoint, model, query, passages, authorize, started_at):
        self.assertEqual((endpoint, model, query), (BASE + "/systemone", MODEL, "ledger"))
        grant = authorize()
        self.assertEqual(grant.token, "test")
        self.assertEqual(grant.authority["agentRunId"], self.fixture.run.pk)
        self.assertEqual(grant.authority["membershipId"], self.fixture.run.membership_ref)
        self.assertEqual(grant.authority["authorizationDigest"], self.fixture.run.authorization.digest)
        self.assertEqual(grant.authority["materialCallRef"], self.reserve.call_args.args[0])
        self.assertTrue(grant.authority["leaseOwner"])
        self.assertIsNone(grant.authority["subagentJobId"])
        self.assertIsNone(grant.authority["subagentLeaseOwner"])
        return [i / len(passages) for i in range(len(passages))]

    def index(self, name, text, source=None):
        owner = self.fixture.file(name, text, source=source)
        return self.fixture.index(owner, text).segments.get()

    def search(self, **args):
        return self.fixture.tool("search_materials", args or {"query": "ledger"}, save=True)[0]

    def assert_receipted_hits(self, actual, baseline):
        # The unbound BM25 baseline has no tool call from which to issue references.
        self.assertEqual(len({hit["citationRef"] for hit in actual}), len(actual))
        for hit in actual:
            self.assertRegex(hit["citationRef"], r"^S[1-9][0-9]+$")
        self.assertEqual([{k: v for k, v in hit.items() if k != "citationRef"} for hit in actual], baseline)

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

    def test_full_candidate_and_receipt_include_evidence_beyond_the_old_byte_limit(self):
        text = "ledger " + "青" * 400 + "完整证据。"
        self.index("long.txt", text)
        self.index("short.txt", "ledger")
        page = self.search(query="ledger", limit=1)
        self.assertIn(text, self.score.call_args.kwargs["passages"])
        hit, = page["hits"]
        self.assertEqual(hit["content"], text)
        evidence, = MaterialEvidenceReceipt.objects.get(pk=page["receiptId"]).evidence
        self.assertEqual(evidence["evidenceSha256"], sha256_bytes(text.encode()))
        self.assertEqual(evidence["locator"]["endByte"], len(text.encode()))
        read, _ = self.fixture.tool("read_material", hit["readMaterial"])
        self.assertEqual(read["items"][0]["content"], text)

    def test_heading_and_header_are_searchable_but_only_row_bytes_are_cited(self):
        title, header = "# ledger", "| region | amount |"
        row = "| north | " + "甲" * 300 + " |"
        last = "| south | " + "乙" * 300 + " |"
        text = "\n".join([title, header, "| --- | --- |", row, last])
        source = self.fixture.file("rates.md", text)
        rep = self.fixture.index(source, text)
        rep.segments.all().delete()
        raw = text.encode()
        manifest = {"pages": [{"pageText": {"page": 1, "text": text},
                               "canonicalStartByte": 0, "canonicalEndByte": len(raw), "canonicalStartLine": 1}]}
        store_search_segments(rep, build_search_segments(rep.pk, manifest, raw))
        page = self.search()
        hit = next(hit for hit in page["hits"] if hit["content"] == last)
        self.assertIn("\n".join([title, header, last]), self.score.call_args.kwargs["passages"])
        self.assertEqual([c["text"] for c in hit["contextSpans"]], [title, header])
        for span in hit["contextSpans"]:
            self.assertEqual(raw[span["startByte"]:span["endByte"]], span["text"].encode())
        receipt = MaterialEvidenceReceipt.objects.get(pk=page["receiptId"])
        evidence = next(e for e in receipt.evidence if e["citationRef"] == hit["citationRef"])
        loc = evidence["locator"]
        self.assertEqual(raw[loc["startByte"]:loc["endByte"]], last.encode())
        self.assertEqual(evidence["evidenceSha256"], sha256_bytes(last.encode()))
        self.score.reset_mock()
        for changed in ([], [{**hit["contextSpans"][0], "text": "unverified"}]):
            KnowledgeSegment.objects.filter(pk=hit["segmentId"]).update(contextSpans=changed)
            with self.assertRaisesRegex(KnowledgeError, "material_segment_digest_mismatch"):
                self.search()
            self.score.assert_not_called()

    def test_escaped_hit_pages_resume_without_rescoring_or_losing_bytes(self):
        texts = ["ledger " + str(i) + "\\" * 16000 for i in range(3)]
        for i, text in enumerate(texts):
            self.index(f"{i}.txt", text)
        page = self.search()
        delivered = []
        while True:
            hit, = page["hits"]
            self.assertNotIn(hit["content"], delivered)
            delivered.append(hit["content"])
            if not page["page"]["nextCursor"]:
                break
            page = self.search(cursor=page["page"]["nextCursor"])
        self.assertCountEqual(delivered, texts)
        self.score.assert_called_once()

    def split_batches(self):
        for i in range(3):
            self.index(f"{i}.txt", f"ledger {i}")
        self.score.side_effect = score_passages
        single, _ = adapter._request(MODEL, "ledger", ["ledger 0"])
        self.enterContext(patch.object(adapter, "_MAX_REQUEST_BYTES", len(single)))
        baseline, _ = self.fixture.tool("search_materials", {"query": "ledger"})
        return baseline["hits"]

    @staticmethod
    def answer(i, score):
        return json.dumps({"model": MODEL, "answers": {f"c{i}": {"type": "noul", "noul": score}}})

    @staticmethod
    def responses(replies):
        remaining = iter(replies)

        def reply(endpoint, body, timeout, permit):
            permit()
            result = next(remaining)
            if isinstance(result, Exception):
                raise result
            return result
        return reply

    def test_batches_share_reservation_and_preserve_bm25_ties_globally(self):
        first, second, third = self.split_batches()
        replies = [self.answer(0, 0.1), self.answer(1, 0.9), self.answer(2, 0.9)]
        with patch.object(adapter, "rerank", side_effect=self.responses(replies)) as post:
            self.assert_receipted_hits(self.search()["hits"], [second, third, first])
        self.assertEqual(post.call_count, 3)
        self.assertEqual(self.secret.call_count, 6)
        self.reserve.assert_called_once()

    def test_later_batch_failure_discards_earlier_scores_and_stops_dispatch(self):
        baseline = self.split_batches()
        replies = [self.answer(0, 0.1), adapter.ModelProviderError("provider_unavailable")]
        with patch.object(adapter, "rerank", side_effect=self.responses(replies)) as post:
            self.assert_receipted_hits(self.search()["hits"], baseline)
        self.assertEqual(post.call_count, 2)
        self.reserve.assert_called_once()

    def test_rotation_before_second_dispatch_rejects_entire_call(self):
        self.split_batches()

        def rotate(encrypted):
            if self.secret.call_count == 4:
                ProviderCredential.objects.filter(pk=self.credential.pk).update(version=2)
            return decrypt_credential_secret(encrypted)

        self.secret.side_effect = rotate
        with patch.object(adapter, "rerank", side_effect=self.responses([self.answer(0, 0.1)])) as post:
            with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
                self.search()
        self.assertEqual(post.call_count, 2)
        self.reserve.assert_called_once()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_lease_revoked_after_preparation_blocks_confirmation(self):
        self.split_batches()

        def revoke(endpoint, body, timeout, permit):
            self.expire()
            permit()
            self.fail("revoked worker released a credential")

        with patch.object(adapter, "rerank", side_effect=revoke) as post:
            with self.assertRaises(WorkspaceLeaseLost):
                self.search()
        post.assert_called_once()
        self.reserve.assert_called_once()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_replacement_lease_after_preparation_cannot_inherit_the_batch(self):
        self.split_batches()

        def replace_claim(endpoint, body, timeout, permit):
            self.expire()
            self.lease = claim_workspace_run(self.fixture.run.pk)
            self.assertIsNotNone(self.lease)
            permit()
            self.fail("replacement inherited a prepared batch")

        with patch.object(adapter, "rerank", side_effect=replace_claim) as post:
            with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
                self.search()
        post.assert_called_once()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_recent_unbound_and_other_provider_never_dispatch(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.assertEqual(len(self.search(query="ledger", ranking="recent")["hits"]), 2)
        unbound, _ = self.fixture.tool("search_materials", {"query": "ledger"})
        self.binding.workspace = Workspace.objects.create(name="Other", createdBy=self.fixture.user)
        self.binding.save()
        self.assert_receipted_hits(self.search()["hits"], unbound["hits"])
        self.score.assert_not_called()
        self.secret.assert_not_called()

    def test_dedicated_routes_use_catalog_endpoint_and_never_read_chat_key(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        for route in CATALOG["decisionModels"]:
            with self.subTest(route=route["providerId"]):
                self.binding.providerId = route["providerId"]
                self.binding.endpoint = route["endpoint"]
                self.binding.model = route["model"]
                self.binding.credentialProvider = None
                self.binding.encryptedSecret = encrypt_credential_secret("isolated")
                self.binding.revision += 1
                self.binding.save()
                self.score.side_effect = score_passages
                def dispatch(endpoint, body, timeout, permit):
                    self.assertEqual(endpoint, route["endpoint"])
                    self.assertEqual(json.loads(body)["model"], route["model"])
                    self.assertNotIn("isolated", body)
                    self.assertEqual(permit(), "isolated")
                    raise TimeoutError

                with patch.object(adapter, "rerank", side_effect=dispatch) as worker:
                    self.assertEqual(len(self.search()["hits"]), 2)
                    worker.assert_called_once()
                self.assertEqual(self.secret.call_count, 2)
                for call in self.secret.call_args_list:
                    self.assertEqual(call.args, (self.binding.encryptedSecret,))
                self.secret.reset_mock()

    def test_disable_retains_credentials_and_changes_next_search(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.binding.enabled = False
        self.binding.revision += 1
        self.binding.save()
        self.assertEqual(len(self.search()["hits"]), 2)
        self.catalog.assert_not_called()
        self.score.assert_not_called()
        self.secret.assert_not_called()
        self.binding.refresh_from_db()
        self.assertEqual(self.binding.credentialProvider_id, self.provider.pk)
        self.binding.enabled = True
        self.binding.revision += 1
        self.binding.save()
        self.assertEqual(len(self.search()["hits"]), 2)
        self.score.assert_called_once()

    def test_workspace_ranking_still_requires_active_membership_and_chat_access(self):
        fixture = self.fixture
        group = WorkspaceGroup.objects.create(workspace=fixture.workspace, name="Team", createdBy=fixture.user)
        self.assertTrue(material_rerank.enabled(fixture.run))
        group.members.add(fixture.membership)
        self.assertTrue(material_rerank.enabled(fixture.run))
        group.members.remove(fixture.membership)
        self.assertTrue(material_rerank.enabled(fixture.run))
        policy = WorkspaceModelAccess.objects.get(workspace=fixture.workspace, family_id=fixture.model.familyId)
        policy.chat_all_members = False
        policy.save(update_fields=["chat_all_members"])
        policy.chat_groups.add(group)
        self.assertFalse(material_rerank.enabled(fixture.run))
        group.members.add(fixture.membership)
        self.assertTrue(material_rerank.enabled(fixture.run))
        fixture.membership.delete()
        self.assertFalse(material_rerank.enabled(fixture.run))

    def test_changed_ranking_during_reservation_blocks_secret_and_dispatch(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.score.side_effect = score_passages
        self.reserve.side_effect = lambda _: WorkspaceMaterialRanking.objects.filter(pk=self.binding.pk).update(
            enabled=False, revision=2,
        )
        with patch("app_core.model_adapter.material_relevance.rerank") as post:
            with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
                self.search()
            post.assert_not_called()
        self.secret.assert_not_called()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_dedicated_key_rotation_during_lookup_blocks_dispatch(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.binding.credentialProvider = None
        self.binding.encryptedSecret = encrypt_credential_secret("first")
        self.binding.save()

        def rotate(value):
            WorkspaceMaterialRanking.objects.filter(pk=self.binding.pk).update(
                revision=2, encryptedSecret=encrypt_credential_secret("second"),
            )
            return decrypt_credential_secret(value)

        self.secret.side_effect = rotate
        self.score.side_effect = score_passages
        with patch("app_core.model_adapter.material_relevance.rerank") as post:
            with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
                self.search()
            post.assert_not_called()
        self.secret.assert_called_once()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_cross_workspace_and_wrong_template_never_release_credentials(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        baseline, _ = self.fixture.tool("search_materials", {"query": "ledger"})
        other = Workspace.objects.create(name="Other", createdBy=self.fixture.user)
        for change in ({"workspace_id": other.pk}, {"template_id": "opencode_zen_go"}, {"apiBase": "https://wrong.example.org"},
                       {"enabled": False}, {"workspace_id": None}):
            with self.subTest(change=change):
                ModelProvider.objects.filter(pk=self.provider.pk).update(**change)
                self.assert_receipted_hits(self.search()["hits"], baseline["hits"])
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
        with patch("app_core.model_adapter.material_relevance.rerank") as post:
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
        with patch("app_core.model_adapter.material_relevance.rerank", side_effect=TimeoutError()) as post:
            self.assert_receipted_hits(self.search()["hits"], baseline["hits"])
            post.assert_called_once()
            self.assertEqual(post.call_args.args[0], self.binding.endpoint)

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
        self.assert_receipted_hits(first["hits"] + second["hits"], baseline["hits"])
        self.score.assert_called_once()

    def test_revoked_grant_during_reservation_prevents_dedicated_dispatch(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.reserve.side_effect = lambda _: self.fixture.grant.delete()
        self.score.side_effect = score_passages
        self.binding.credentialProvider = None
        self.binding.encryptedSecret = encrypt_credential_secret("isolated")
        self.binding.save()
        with patch("app_core.model_adapter.material_relevance.rerank") as post:
            with self.assertRaises(KnowledgeError):
                self.search()
            self.reserve.assert_called_once()
            post.assert_not_called()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_catalog_timeout_cannot_deliver_after_lease_expires(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")

        def timeout(**kwargs):
            self.expire()
            raise TimeoutError

        self.catalog.side_effect = timeout
        with self.assertRaises(WorkspaceLeaseLost):
            self.search()
        self.score.assert_not_called()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def expire(self):
        AgentRun.objects.filter(pk=self.fixture.run.pk).update(lease_expires_at=timezone.now())

    def cancel_run(self):
        cancel_workspace_run(self.fixture.run)

    def test_stop_during_reservation_blocks_dispatch_with_valid_lease(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.reserve.side_effect = lambda *_: self.cancel_run()
        with self.assertRaises(WorkspaceLeaseLost):
            self.search()
        self.reserve.assert_called_once()
        self.secret.assert_not_called()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_stop_during_scoring_blocks_delivery_with_valid_lease(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")

        def score_then_stop(**kwargs):
            scores = self.reverse(**kwargs)
            self.cancel_run()
            return scores

        self.score.side_effect = score_then_stop
        with self.assertRaises(WorkspaceLeaseLost):
            self.search()
        self.secret.assert_called_once()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

    def test_expired_execution_lease_cannot_release_credentials(self):
        self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")
        self.expire()
        with self.assertRaises(WorkspaceLeaseLost):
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

    def test_changed_term_index_invalidates_pool_before_dispatch(self):
        from .models import KnowledgeSegmentTerms

        segment = self.index("one.txt", "ledger")
        self.index("two.txt", "ledger ledger")

        def rewrite(_call):
            KnowledgeSegmentTerms.objects.filter(segment_id=segment.pk).update(frequencies={"ledger": 42})

        self.reserve.side_effect = rewrite
        with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
            self.search()
        self.secret.assert_not_called()
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())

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
