"""Synthetic rule and exclusivity changes. Expected results include every group field."""
from unittest import TestCase

from .identity_group_projection import project_memberships, resolve_memberships


A1, A2, A3 = ("01", "A"), ("02", "A"), ("03", "A")
B1, B3 = ("01", "B"), ("03", "B")
C1, C2 = ("01", "C"), ("02", "C")
GROUPS = {"A": ("教学资料", 0), "B": ("研究资料", 0), "C": ("教学服务", 0)}
SHARED = {"A": "X", "B": "X"}


def inputs(*, targets=("A",), exclusive_only=False, before=(), after=(), active=None, future=None, others=(),
           current=None, proposed=None, pending=None, reissued=(), groups=GROUPS):
    return dict(
        targets=set(targets), exclusive_only=exclusive_only, before=set(before), after=set(after),
        active=set(before if active is None else active), future=set(after if future is None else future),
        others=set(others), current=current or {}, proposed=(current if proposed is None else proposed) or {},
        pending=pending or {}, reissued=set(reissued), groups=groups,
    )


def distribution(*, added=0, removed=0, retained=0, reissued=0):
    return {"added": added, "removed": removed, "retained": retained, "reissued": reissued}


def row(group, counts, *, related=False, restricted=0, gained=0, lost=0, unchanged=0, pending=0,
        conflicts=0, resolved=0, independent=0):
    return {
        "groupId": group, "name": GROUPS[group][0], "relation": "related" if related else "direct",
        "restrictedCount": restricted, "distribution": counts,
        "effective": {"gained": gained, "lost": lost, "unchanged": unchanged},
        "pending": pending, "conflicts": conflicts, "resolved": resolved, "independent": independent,
    }


def impact(members, assignments, counts, *rows, changed=0, pending=0, conflicts=0, resolved=0, independent=0):
    return {
        "members": members, "assignments": assignments, "distribution": counts, "groups": list(rows),
        "effectiveMembersChanged": changed, "pending": pending,
        "conflicts": conflicts, "resolved": resolved, "independent": independent,
    }


class MembershipProjectionTests(TestCase):
    def test_rule_and_pool_impacts(self):
        empty = distribution()
        removed = distribution(removed=1)
        kept = distribution(retained=1)
        added = distribution(added=1)
        replaced = distribution(removed=1, added=1, reissued=1)
        cases = [
            ("review", inputs(before=[A1, A2, A3], others=[A1, B3], current=SHARED,
                              groups={**GROUPS, "B": ("研究资料", 2)}),
             impact(3, 3, distribution(removed=3),
                    row("A", distribution(removed=3), lost=1, unchanged=1, independent=1),
                    row("B", None, related=True, restricted=2, gained=1, resolved=1),
                    changed=2, resolved=1, independent=1)),
            ("independent", inputs(before=[A1], others=[A1]),
             impact(1, 1, removed, row("A", removed, unchanged=1, independent=1), independent=1)),
            ("blocked", inputs(before=[A3], others=[B3], current=SHARED),
             impact(1, 1, removed, row("A", removed), row("B", None, related=True, gained=1, resolved=1),
                    changed=1, resolved=1)),
            ("threeBlocked", inputs(before=[A1], others=[B1, C1], current={**SHARED, "C": "X"}),
             impact(1, 1, removed, row("A", removed))),
            ("newBlock", inputs(after=[A1], others=[B1], current=SHARED),
             impact(1, 1, added, row("A", added, conflicts=1), row("B", None, related=True, lost=1, conflicts=1),
                    changed=1, conflicts=1)),
            ("replace", inputs(before=[A1], after=[A1], reissued=[A1]),
             impact(1, 1, replaced, row("A", replaced, unchanged=1))),
            ("samePlusNew", inputs(targets=["A", "C"], before=[A1], after=[A1], pending={"C": {"01"}}),
             impact(1, 1, kept, row("A", kept, unchanged=1), row("C", empty, pending=1), pending=1)),
            ("casMove", inputs(targets=["A", "C"], before=[A2], pending={"C": {"02"}}),
             impact(1, 1, removed, row("A", removed, lost=1), row("C", empty, pending=1), changed=1, pending=1)),
            ("casUnknown", inputs(pending={"A": None}),
             impact(0, 0, empty, row("A", empty, pending=None), pending=None)),
            ("excluded", inputs(before=[A2], pending={"A": set()}),
             impact(1, 1, removed, row("A", removed, lost=1), changed=1)),
            ("knownUnverified", inputs(targets=["A", "C"], pending={"A": {"02"}, "C": {"02"}}),
             impact(0, 0, empty, row("A", empty, pending=1), row("C", empty, pending=1), pending=1)),
            ("directoryPaused", inputs(targets=["A", "C"], after=[A1, C1, A2, C2], future=[A1, C1]),
             impact(2, 4, distribution(added=4),
                    row("A", distribution(added=2), gained=1), row("C", distribution(added=2), gained=1), changed=1)),
            ("frozen", inputs(before=[A1, A2], after=[A1, A2]),
             impact(2, 2, distribution(retained=2), row("A", distribution(retained=2), unchanged=2))),
            ("deleteKeep", inputs(before=[A1], after=[A1], others=[A2]),
             impact(1, 1, kept, row("A", kept, unchanged=1))),
            ("deleteRemove", inputs(targets=["A", "C"], before=[A1, C1], others=[A1]),
             impact(1, 2, distribution(removed=2), row("A", removed, unchanged=1, independent=1),
                    row("C", removed, lost=1), changed=1, independent=1)),
            ("poolJoin", inputs(exclusive_only=True, others=[A1, B1], current={"B": "X"}, proposed=SHARED),
             impact(0, 0, None, row("A", None, lost=1, conflicts=1), row("B", None, related=True, lost=1, conflicts=1),
                    changed=1, conflicts=1)),
            ("poolLeave", inputs(exclusive_only=True, others=[A1, B1], current=SHARED, proposed={"B": "X"}),
             impact(0, 0, None, row("A", None, gained=1, resolved=1), row("B", None, related=True, gained=1, resolved=1),
                    changed=1, resolved=1)),
            ("poolMove", inputs(exclusive_only=True, others=[A1, B1, C1],
                                current={**SHARED, "C": "Y"}, proposed={"A": "Y", "B": "X", "C": "Y"}),
             impact(0, 0, None, row("A", None), row("B", None, related=True, gained=1, resolved=1),
                    row("C", None, related=True, lost=1, conflicts=1), changed=1, conflicts=1, resolved=1)),
            ("invalidated", inputs(before=[A1], active=[]),
             impact(1, 1, removed, row("A", removed))),
            ("waitAndHold", inputs(before=[A1], others=[A1], pending={"A": {"01"}}),
             impact(1, 1, removed, row("A", removed, unchanged=1, pending=1, independent=1),
                    pending=1, independent=1)),
        ]
        for name, facts, expected in cases:
            with self.subTest(name):
                self.assertEqual(project_memberships(**facts), expected)

    def test_direct_groups_first_with_partial_pending_information(self):
        facts = inputs(targets=["C", "B"], after=[B1], others=[A1], current=SHARED,
                       pending={"B": None, "C": {"02"}})
        result = project_memberships(**facts)
        self.assertIsNone(result["pending"])
        self.assertEqual([(group["groupId"], group["pending"]) for group in result["groups"]],
                         [("B", None), ("C", 1), ("A", 0)])

    def test_blank_pool_is_not_an_exclusive_set(self):
        effective, blocked = resolve_memberships({A1, B1, C1, A2}, {"A": "", "B": ""})
        self.assertEqual(effective, {A1, B1, C1, A2})
        self.assertEqual(blocked, set())
