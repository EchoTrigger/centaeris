"""Bind private context summaries to the authorized, complete turns of one Session."""
from dataclasses import dataclass, field
from typing import Literal

from .model_usage import ModelAttempt
from .models import ModelRunLog, SessionEvent


@dataclass(frozen=True)
class ChatRequest:
    fingerprint: str
    summary_through: int | None = None


@dataclass
class PendingRequest:
    attempt: ModelAttempt
    request: ChatRequest
    api: str
    sent_text: bool = False

    def outcome(self, status, error, usage):
        if status in ("not_sent", "unmetered_rejection") and (self.sent_text or usage is not None):
            return "error", "provider_response_invalid"
        if status == "unmetered_rejection" and error == "rate_limited":
            # Older stored 429s did not distinguish Retry-After. Keep explicit
            # evidence for a new worker while leaving old receipts untouched.
            return status, "rate_limited_without_retry_after"
        return status, error


@dataclass
class RetryGate:
    # A normal transport retry must repeat the exact request. A context
    # rejection instead permits one shorter main request, possibly after
    # an independently admitted summary. Both paths survive a takeover.
    repeat: ChatRequest | None = None
    rejected: str = ""
    context_retry: Literal["shorten", "resume", "used"] | None = None
    blocked: bool = False

    def check(self, request, *, has_summary):
        if self.blocked or (self.repeat and self.repeat != request):
            raise ValueError("chat_retry_denied")
        if self.rejected:
            if (request.fingerprint == self.rejected or (not request.summary_through and not has_summary)
                    or (request.summary_through and self.context_retry == "resume")):
                raise ValueError("chat_retry_denied")

    def settled(self, request, status, error):
        if status == "success":
            self.repeat = None
            if self.rejected:
                if request.summary_through:
                    self.context_retry = "resume"
                else:
                    self.context_retry = "used"
                    self.rejected = ""
        elif self.repeat or self.rejected:
            self.blocked = True
        elif status == "not_sent" or (status == "unmetered_rejection" and error == "rate_limited_without_retry_after"):
            self.repeat = request
        elif (status == "unmetered_rejection" and error == "context_length_exceeded"
              and not request.summary_through and not self.context_retry):
            self.rejected = request.fingerprint
            self.context_retry = "shorten"
        else:
            self.blocked = True


@dataclass
class ChatCompaction:
    route_digest: str
    history_after: int
    turn_ends: dict[int, int] = field(default_factory=dict)
    summary: dict | None = None
    replay_input_tokens: int | None = None
    rejected_turn: int | None = None

    def context(self, window, retry):
        data = {"window": window, "turnEnds": list(self.turn_ends)}
        if self.replay_input_tokens is not None:
            data["replayInputTokens"] = self.replay_input_tokens
        if retry:
            data["retry"] = retry
        if retry == "used":
            data["rejectedTurn"] = self.rejected_turn
        if self.summary:
            data["summary"] = self.summary
        return data

    def binding(self, attempt_id, through):
        if (type(through) is not int or through not in self.turn_ends
                or (self.summary and through <= self.summary["through"])):
            raise ValueError("chat_compaction_invalid")
        return {
            "attemptId": attempt_id, "routeDigest": self.route_digest, "historyAfter": self.history_after,
            "through": through, "throughSequence": self.turn_ends[through],
        }

    def accept(self, item):
        through = item["through"]
        text = item["text"]
        if (not isinstance(text, str) or not text.strip() or "\0" in text
                or item != {**self.binding(item["attemptId"], through), "text": text}):
            raise ValueError("chat_response_conflict")
        self.summary = {"through": through, "text": text}
        # A new summary changes the prefix measured by every earlier request.
        self.replay_input_tokens = None

    def load_previous(self, run):
        if not self.turn_ends:
            return
        previous = SessionEvent.objects.filter(
            session_id=run.session_id, workspace_id=run.workspace_id, agent_run__user_id=run.user_id,
            agent_run__membership_ref=run.membership_ref, sequence__gt=self.history_after,
            payload__type="workspace_compaction", payload__payload__historyAfter=self.history_after,
            payload__payload__routeDigest=self.route_digest,
        ).exclude(agent_run=run).order_by("-sequence").values_list("agent_run_id", "payload__payload").first()
        if previous:
            run_id, item = previous
            if not ModelRunLog.objects.filter(
                pk=item["attemptId"], agentRunId=run_id, workspaceId=run.workspace_id,
                userId=run.user_id, modelConfig_id=run.modelConfig_id, status="success",
            ).exists():
                raise ValueError("chat_response_conflict")
            self.accept(item)
