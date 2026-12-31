"""Offline checks protecting the live gate against false positive citations."""
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("material_live_gate", Path(__file__).with_name("platform-mcp-live-run.py"))
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class CitationExposureTests(unittest.TestCase):
    def setUp(self):
        self.citation = {"citationId": "citation:one", "sourceUrl": "/api/citations/citation:one",
                         "sourceToolCallId": "call-1"}
        self.snapshot = {"schema": "workspace.citations.v3", "sessionId": "session", "agentRunId": "run",
                         "answer": {"sourceSequence": "8", "references": [
                             {"ref": "S201", "number": 1, "citationId": "citation:one"}]},
                         "citations": [self.citation]}
        self.binding = {"sourceSequence": "5", "sourceToolCallId": "call-1", "snapshot": self.snapshot}

    def visible(self, binding, snapshot=None):
        return gate.cited_sources(snapshot or self.snapshot, {"sessionId": "session", "bindings": [binding]},
                                  "session", "run", {"5": "call-1"})

    def test_answer_or_tool_text_is_not_a_browser_citation(self):
        for kind in ("assistant_message", "tool_result"):
            transcript = {"type": kind, "payload": {"citationId": "citation:one", "modelMarkdown": "citation:one"}}
            self.assertFalse(self.visible(transcript))
        self.assertFalse(self.visible(self.binding, self.snapshot | {"answer": None}))
        self.assertFalse(self.visible(self.binding, self.snapshot | {"citations": []}))

    def test_answer_reference_requires_exact_source_run_step_and_tool_result(self):
        self.assertEqual(self.visible(self.binding), {"citation:one"})
        for changes in ({"sourceSequence": "4"}, {"sourceToolCallId": "other"}):
            self.assertFalse(self.visible(self.binding | changes))
        for changes in ({"sessionId": "other"}, {"agentRunId": "other"}, {"schema": "unknown"},
                        {"answer": {"sourceSequence": "9", "references": self.snapshot["answer"]["references"]}},
                        {"citations": [self.citation | {"sourceUrl": "/wrong"}]},
                        {"citations": [self.citation | {"citationId": "citation:other"}]}):
            with self.subTest(changes=changes):
                self.assertFalse(self.visible(self.binding | {"snapshot": self.snapshot | changes}))


if __name__ == "__main__":
    unittest.main()
