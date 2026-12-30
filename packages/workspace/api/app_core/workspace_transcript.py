"""Project the empty Session log before the first committed transcript event."""

from django.conf import settings

from .models import SessionEvent
from .runtime_client import TranscriptRuntimeError


def _empty_projection(body, water):
    if settings.WORKSPACE_EXECUTOR != "worker" or water != "0":
        return None
    # A zero cursor is also a valid request for an old view of a nonempty
    # session. Never replace that session's real projection with a blank one.
    if SessionEvent.objects.filter(session_id=body["sessionId"]).exists():
        return None
    generation = "empty-" + body["sessionId"]
    if body["projectionGeneration"] not in (None, generation):
        raise TranscriptRuntimeError({"error": "transcript_view_invalidated"})
    return {
        "sessionId": body["sessionId"],
        "projectionVersion": body["projectionVersion"],
        "projectionGeneration": generation,
    }


def read_transcript_page(body, read_history):
    identity = _empty_projection(body, body["sourceHighWater"])
    if identity is None:
        return read_history(body)
    if body["olderCursor"] is not None or "anchorSequence" in body:
        raise TranscriptRuntimeError({"error": "transcript_view_invalidated"})
    return {
        **identity, "schema": "transcript.page.v1", "sourceHighWater": "0",
        "blocks": [], "hasOlder": False, "olderCursor": None, "resumeCursors": [],
    }


def read_transcript_patches(body, read_history):
    identity = _empty_projection(body, body["throughSourceHighWater"])
    if identity is None:
        return read_history(body)
    if body["afterSourceHighWater"] != "0" or body["projectionGeneration"] is None:
        raise TranscriptRuntimeError({"error": "transcript_view_invalidated"})
    return {
        **identity, "schema": "transcript.patch.page.v1", "throughSourceHighWater": "0",
        "patches": [], "nextSourceHighWater": "0", "hasMore": False,
    }
