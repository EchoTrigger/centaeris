"""Rule management reads cross the real HTTP and OpenAPI boundaries using synthetic identities."""
from datetime import timedelta

from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from jsonschema import Draft202012Validator

from .identity import register_provider
from .models import (
    DirectoryGroup, ExternalIdentity, IdentityGroup, IdentityGroupMatch, IdentityGroupPause, IdentityGroupRule,
    IdentityGroupRuleDefinition, IdentityGroupVerification, Workspace, WorkspaceGroup, WorkspaceMembership,
)
from .sso_config import provider_for
from .test_directory_groups import login_provider
from .test_identity_group_http import CONTRIBUTORS, RULE
from .test_identity_group_lifecycle import PublicationFixture


GROUP = "/groups/{group_id}/rules"
SEARCH = "/rules/search"


class RuleReadTests(PublicationFixture, TestCase):
    def links(self, group):
        return self.rule_request("get", GROUP, group_id=group.pk)

    def roster(self, group):
        path = "/api/workspaces/{workspace_id}/groups/{group_id}/members"
        response = self.browser.get(path.format(workspace_id=self.workspace.pk, group_id=group.pk))
        self.assertEqual(response.status_code, 200, response.content)
        responses = self.schema["paths"][path]["get"]["responses"]
        success = next(item for code, item in responses.items() if str(code) == "200")
        schema = success["content"]["application/json"]["schema"]
        Draft202012Validator({**schema, "components": self.schema["components"]}).validate(response.json())
        return response.json()["members"]

    def sources(self):
        data = self.rule_request("get", CONTRIBUTORS, group_id=self.group.pk, membership_id=self.member.pk)
        self.assertEqual((data["membershipId"], data["userId"]), (self.member.pk, str(self.member.user_id)))
        return data["sources"]

    def test_index_detail_and_options_have_different_read_scopes(self):
        DirectoryGroup.objects.create(connection=self.directory, display_name="Another team")
        rule = {**self.rule, "excludedUserIds": [str(self.member.user_id)], "name": "🎓" * 100}
        rule_id = self.save_candidate(rule)["ruleId"]
        listing = self.rule_request()
        self.assertEqual(set(listing), {"revision", "rules", "availableActions", "blockedActions"})
        self.assertEqual(listing["availableActions"], ["create"])
        summary, = listing["rules"]
        self.assertEqual(summary["name"], rule["name"])
        self.assertNotIn("rule", summary)
        self.assertNotIn("excludedUserIds", str(listing))
        self.assertNotIn("directoryGroupId", str(listing))
        self.assertEqual(summary["publication"], "neverPublished")
        self.assertEqual(summary["availableActions"], ["edit", "test", "activate", "delete"])
        self.assertEqual(summary["publishedTargets"], [])
        self.assertEqual(summary["candidateTargets"], [{"id": self.group.pk, "name": self.group.name}])

        current = self.rule_request("get", RULE, rule_id=rule_id)
        self.assertEqual(current["revision"], listing["revision"])
        self.assertEqual(current["summary"], summary)
        self.assertEqual(current["candidate"], rule)
        self.assertIsNone(current["published"])
        self.assertTrue(current["canChangeProvider"])
        self.assertEqual(current["directoryGroups"], [{"id": str(self.team.pk), "name": self.team.display_name}])

        choices = self.rule_request("get", "/options")
        self.assertEqual(choices["revision"], listing["revision"])
        self.assertEqual(choices["limits"], {"targets": 100, "exclusions": 100, "executions": 512})
        self.assertEqual(len(choices["providers"][0]["directoryGroups"]), 2)
        self.assertCountEqual([row["id"] for row in choices["targets"]], [self.group.pk, self.second.pk])

        self.rule_action("activate", rule_id)
        current = self.rule_request("get", RULE, rule_id=rule_id)
        self.assertNotEqual(current["revision"], listing["revision"])
        self.assertEqual(current["published"], rule)
        self.assertFalse(current["canChangeProvider"])
        self.assertEqual(current["summary"]["publication"], "unchanged")
        self.assertEqual(current["summary"]["availableActions"], ["test", "deactivate"])

    def test_unavailable_provider_does_not_disable_maintenance_or_reveal_private_metadata(self):
        self.verify()
        rule_id = self.publish_rule(self.rule)
        self.registration.enabled = False
        self.registration.save(update_fields=["enabled"])
        listing = self.rule_request()
        summary, = listing["rules"]
        self.assertEqual(listing["availableActions"], [])
        self.assertEqual(listing["blockedActions"], [{"action": "create", "reason": "providerUnavailable"}])
        self.assertEqual(summary["source"]["status"], "providerUnavailable")
        self.assertEqual(summary["availableActions"], ["deactivate"])
        self.assertEqual(self.rule_request("get", "/options")["providers"], [])
        self.assertEqual(self.sources(), [])
        self.rule_action("deactivate", rule_id)
        current = self.rule_request("get", RULE, rule_id=rule_id)
        self.assertEqual(current["directoryGroups"], [])
        self.assertEqual(current["summary"]["availableActions"], ["revoke", "delete"])
        self.assertEqual(current["summary"]["blockedActions"], [
            {"action": action, "reason": "providerUnavailable"} for action in ("edit", "test", "activate")
        ])
        self.rule_action("revoke", rule_id)
        self.assertEqual(self.rule_request()["rules"][0]["availableActions"], ["delete"])

    def test_group_link_tracks_published_candidate_and_deleted_retention_separately(self):
        self.verify()
        rule_id = self.publish_rule(self.rule)
        source, = self.sources()
        self.assertEqual(source["exclusionStatus"], "deactivateFirst")
        self.assertEqual(source["availableActions"], ["test", "deactivate"])
        self.assertEqual(self.links(self.group)["links"][0]["relations"], ["candidateTarget", "publishedTarget"])
        self.rule_action("deactivate", rule_id)
        self.assertEqual(self.sources()[0]["exclusionStatus"], "available")
        self.save_candidate({
            **self.rule, "name": "Different", "targets": [{"groupId": self.second.pk, "exclusiveSet": ""}],
            "excludedUserIds": [str(self.member.user_id)],
        }, rule_id)
        a, b = self.links(self.group), self.links(self.second)
        self.assertEqual(a["links"][0]["relations"], ["publishedTarget", "retainedAssignment"])
        self.assertEqual(b["links"][0]["relations"], ["candidateTarget"])
        self.assertEqual(a["links"][0]["summary"], b["links"][0]["summary"])
        self.assertEqual(a["links"][0]["summary"]["publication"], "changed")
        self.assertEqual((a["effectiveCount"], b["effectiveCount"]), (1, 0))
        self.assertEqual(b["links"][0]["retained"]["count"], 0)
        self.assertEqual(a["availableActions"], ["create", "changeExclusiveSet"])
        source, = self.sources()
        self.assertEqual(source["exclusionStatus"], "excluded")
        self.assertEqual(source["name"], self.rule["name"])
        retained = {"count": 1, "earliest": source["expiresAt"], "latest": source["expiresAt"]}
        self.assertEqual(a["links"][0]["retained"], retained)
        self.rule_action("delete", rule_id, removeAssignments=False)
        self.assertEqual(self.links(self.second)["links"], [])
        self.assertEqual(self.links(self.group)["links"], [{
            "kind": "deletedRetention", "ruleId": rule_id, "name": self.rule["name"],
            "retained": retained, "availableActions": ["revoke"],
        }])
        self.rule_request("get", RULE, rule_id=rule_id, status=404)
        source, = self.sources()
        self.assertEqual(source["state"], "deletedRetention")
        self.assertEqual(self.roster(self.group)[0]["sourceCount"], 1)
        self.assertEqual(source["exclusionStatus"], "unavailable")
        self.assertEqual(source["availableActions"], ["revoke"])
        self.rule_action("revoke", rule_id)
        self.assertEqual(self.links(self.group)["links"], [])
        self.assertEqual(self.sources(), [])

    def test_membership_and_retention_are_distinct_even_at_the_same_revision(self):
        self.verify()
        rule_id = self.publish_rule(self.rule)
        self.rule_action("deactivate", rule_id)
        live = self.links(self.group)
        IdentityGroupPause.objects.create(workspace=self.workspace, user=self.member.user)
        paused = self.links(self.group)
        self.assertEqual(live["revision"], paused["revision"])
        self.assertEqual((paused["effectiveCount"], paused["conflictCount"]), (0, 0))
        self.assertEqual(paused["links"][0]["retained"]["count"], 1)
        self.assertEqual(self.sources(), [])
        IdentityGroupVerification.objects.update(expires_at=timezone.now() - timedelta(minutes=2))
        expired = self.links(self.group)
        self.assertEqual(expired["links"][0]["retained"], {"count": 0, "earliest": None, "latest": None})
        self.assertNotIn("revoke", expired["links"][0]["summary"]["availableActions"])

    def test_independent_sources_count_once_and_only_real_conflicts_are_listed(self):
        self.enterContext(self.settings(SSO_PROVIDERS=[
            login_provider(key, allowedAttributes=["user"]) for key in ("main", "other")
        ]))
        original = self.publish_rule(self.rule)
        self.verify(("user", "00000001"))
        provider = provider_for("other").source
        register_provider(provider)
        profile = {**self.rule, "condition": {"mode": "basic", **self.basic["conditions"]}}
        second = self.publish_rule({**profile, "providerId": "other", "name": "Other source"})
        identity = ExternalIdentity.objects.create(
            user=self.member.user, provider_id="other", provider_fingerprint=provider.fingerprint, subject="linked",
        )
        first = IdentityGroupVerification.objects.get()
        proof = IdentityGroupVerification.objects.create(
            identity=identity, membership=self.member, revision_id=provider.revision, access_revision=0,
            started_at=first.started_at, verified_at=first.verified_at, expires_at=first.expires_at,
        )
        IdentityGroupMatch.objects.create(
            rule=IdentityGroupRule.objects.get(definition_id=second), verification=proof,
            evidence_started_at=proof.started_at, source_revision=provider.revision, access_revision=0,
            valid_until=proof.expires_at,
        )
        self.assertCountEqual([source["ruleId"] for source in self.sources()], [original, second])
        member, = self.roster(self.group)
        self.assertEqual((member["membershipId"], member["sourceCount"]), (self.member.pk, 2))
        self.assertEqual(self.links(self.group)["effectiveCount"], 1)
        self.set_exclusive(self.group.pk, "category")
        conflicting = self.publish_rule({
            **profile, "name": "Competing", "targets": [{"groupId": self.second.pk, "exclusiveSet": "category"}],
        })
        self.verify(("user", "00000001"))
        self.assertEqual(self.sources(), [])
        current = self.links(self.group)
        self.assertEqual((current["effectiveCount"], current["conflictCount"]), (0, 1))
        self.assertEqual(self.roster(self.group), [])
        self.assertEqual({
            item["group"]["id"]: {rule["ruleId"] for rule in item["rules"]} for item in current["conflicts"]
        }, {self.group.pk: {original, second}, self.second.pk: {conflicting}})
        self.set_exclusive(self.second.pk, "")
        self.assertEqual(self.links(self.group)["conflicts"], [])
        self.assertEqual(len(self.sources()), 2)

    def test_manual_members_disable_automatic_takeover_and_system_groups_are_not_targets(self):
        self.group.members.add(self.member)
        result = self.links(self.group)
        self.assertEqual(result["effectiveCount"], 1)
        self.assertEqual(result["group"]["manualCount"], 1)
        self.assertEqual(result["availableActions"], [])
        self.assertEqual(result["blockedActions"], [{"action": "create", "reason": "manualMembers"}])
        system, _ = WorkspaceGroup.objects.get_or_create(
            workspace=self.workspace, kind="all_members", defaults={"name": "Everyone", "createdBy": self.user},
        )
        self.rule_request("get", GROUP, group_id=system.pk, status=404)
        for group in (self.group, system):
            members = self.roster(group)
            self.assertTrue(members)
            for member in members:
                self.assertNotIn("sourceCount", member)

    def test_rule_search_returns_only_ids_of_current_candidates_and_binds_the_revision(self):
        expression = self.save_candidate({**self.rule, "condition": {
            "mode": "advanced", "expression": self.advanced["conditions"]["expression"],
        }})["ruleId"]
        basic = self.save_candidate({
            **self.rule, "name": "Basic", "condition": {"mode": "basic", **self.basic["conditions"]},
        })["ruleId"]
        directory = self.save_candidate({**self.rule, "name": "Directory"})["ruleId"]
        listing = self.rule_request()
        self.assertNotIn("expression", str(listing))
        revision = listing["revision"]
        for query, ids in [
            ("  SIZE(  ", [expression]), ("user", [basic, expression]), ("lengthAtMost", [basic]),
            ("8", [basic, expression]), ("Readers", [directory]), ("private-value", []),
        ]:
            result = self.rule_request("post", SEARCH, {"revision": revision, "query": query})
            self.assertEqual(set(result), {"revision", "ruleIds"})
            self.assertEqual(result["revision"], revision)
            self.assertCountEqual(result["ruleIds"], ids)
        for query in ("", " ", 8, ["user"], "x" * 2049):
            self.rule_request("post", SEARCH, {"revision": revision, "query": query}, status=400)
        payload = {"revision": revision, "query": "SIZE("}
        self.rule_request("post", SEARCH, payload, csrf=False, status=403)
        self.rule_action("delete", expression, removeAssignments=False)
        self.rule_request("post", SEARCH, payload, status=409)
        payload["revision"] = self.rule_request()["revision"]
        self.assertEqual(self.rule_request("post", SEARCH, payload)["ruleIds"], [])

    def test_read_scope_ignores_foreign_resources_and_blocks_non_administrators(self):
        rule_id = self.save_candidate(self.rule)["ruleId"]
        another = Workspace.objects.create(name="Other", createdBy=self.user)
        foreign = WorkspaceGroup.objects.create(workspace=another, name="Unrelated", createdBy=self.user)
        other_member = WorkspaceMembership.objects.create(workspace=another, user=self.member.user)
        self.rule_request("get", GROUP, group_id=foreign.pk, status=404)
        self.rule_request("get", CONTRIBUTORS, group_id=self.group.pk, membership_id=other_member.pk, status=404)
        self.rule_request("get", RULE, rule_id="invalid", status=404)
        viewer = self.local_browser()
        revision = self.rule_request()["revision"]
        for browser, status in ((viewer, 404), (Client(enforce_csrf_checks=True), 401)):
            for route, ids in (
                ("", {}), ("/options", {}), (RULE, {"rule_id": rule_id}), (GROUP, {"group_id": self.group.pk}),
                (CONTRIBUTORS, {"group_id": self.group.pk, "membership_id": self.member.pk}),
            ):
                self.rule_request("get", route, browser=browser, status=status, **ids)
            self.rule_request("post", SEARCH, {"revision": revision, "query": "user"}, browser=browser, status=status)

    def test_index_details_and_search_queries_do_not_grow_with_rule_count(self):
        first = self.publish_rule(self.rule)

        def count_reads(expected):
            with CaptureQueriesContext(connection) as index_queries:
                listing = self.rule_request()
            self.assertEqual(len(listing["rules"]), expected)
            with CaptureQueriesContext(connection) as detail_queries:
                self.rule_request("get", RULE, rule_id=first)
            with CaptureQueriesContext(connection) as search_queries:
                found = self.rule_request("post", SEARCH, {"revision": listing["revision"], "query": "Readers"})
            self.assertEqual(len(found["ruleIds"]), expected)
            return len(index_queries), len(detail_queries), len(search_queries)

        baseline = count_reads(1)
        source = IdentityGroupRuleDefinition.objects.get(pk=first)
        groups = WorkspaceGroup.objects.bulk_create([
            WorkspaceGroup(workspace=self.workspace, name=f"Group {i}", createdBy=self.user) for i in range(49)
        ])
        targets = IdentityGroup.objects.bulk_create([IdentityGroup(group=group) for group in groups])
        rows = IdentityGroupRuleDefinition.objects.bulk_create([
            IdentityGroupRuleDefinition(
                workspace=self.workspace, name=g.name, published_name=g.name, provider=self.registration,
                state="active", version=1, published_at=source.published_at, draft={**source.draft, "groupIds": [g.pk]},
            ) for g in groups
        ])
        IdentityGroupRule.objects.bulk_create([
            IdentityGroupRule(
                target=target, definition=row, provider=self.registration, mode="directory", version=1,
                published_at=source.published_at, directory_group=self.team, conditions={},
            ) for row, target in zip(rows, targets)
        ])
        self.assertEqual(count_reads(50), baseline)
