import json
from pathlib import Path

from django.test import SimpleTestCase


class ModelReasoningTests(SimpleTestCase):
    def test_live_reasoning_snapshot_and_wake_preserve_revision_identity(self):
        from types import SimpleNamespace
        from . import agent_run_stream

        reasoning = json.loads((Path(__file__).resolve().parents[4] / "tests/fixtures/live_reasoning.json").read_text(encoding="utf-8"))
        identity = {key: reasoning[key] for key in ("blockId", "requestId")}
        meta = {"messageId": "message:turn-1:assistant", "turnId": "turn-1", "afterSequence": "4", "revision": "2",
            "textResetRevision": "0", "reasoningResetRevision": "1", "reasoning": json.dumps(identity)}
        state = agent_run_stream._live_state(meta, "answer", reasoning["text"])
        self.assertEqual(state["reasoning"], reasoning)
        self.assertEqual((state["revision"], state["text"]), (2, "answer"))
        signal = {"schema": "agent_run.transient.signal.v1", "kind": "live", "agentRunId": "run-1", **{key: value for key, value in state.items() if key not in {"text", "reasoning"}}}
        self.assertEqual(agent_run_stream._decode_signal(SimpleNamespace(id="run-1"), {"signal": json.dumps(signal)}), signal)
        for invalid in ({**reasoning, "duration": 1}, {**reasoning, "blockId": "wrong"}, {**reasoning, "text": 3}):
            with self.subTest(invalid=invalid), self.assertRaises((ValueError, RuntimeError)):
                agent_run_stream._live_state({**meta, "reasoning": json.dumps(invalid)}, "answer", reasoning["text"])
