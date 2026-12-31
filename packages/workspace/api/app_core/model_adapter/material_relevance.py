"""Build complete Jev batches and authorize them at dispatch."""

from collections.abc import Callable
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import time

import httpx

from ..material_contract import KnowledgeError
from ..model_background import rerank
from ..models import validate_model_endpoint
from .common import ModelProviderError, model_database_operation


logger = logging.getLogger(__name__)
_TIMEOUT_SECONDS = 8.0
_MAX_REQUEST_BYTES = 96 * 1024
_MAX_RESPONSE_BYTES = 32 * 1024
# Local input planning target, independent of the HTTP body limit.
_JEV_CONTEXT_TOKENS = 32_000
_PROBE = json.loads(Path(__file__).with_name("material_probe.json").read_text(encoding="utf-8"))


def probe_inputs() -> dict:
    return {"query": _PROBE["query"], "passages": list(_PROBE["passages"])}


@dataclass(frozen=True)
class DispatchGrant:
    token: str = field(repr=False)
    authority: dict = field(repr=False)


class _BatchTooLarge(ValueError):
    pass


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _request(model, query, passages, offset=0):
    if (
        not isinstance(model, str) or not model.strip()
        or not isinstance(query, str) or not query.strip()
        or not 1 <= len(passages) <= 50
        or any(not isinstance(text, str) or not text.strip() for text in passages)
    ):
        raise ValueError
    if len(model) + len(query) + sum(map(len, passages)) > _MAX_REQUEST_BYTES:
        raise _BatchTooLarge
    candidates = [{"ref": f"c{i}", "text": text} for i, text in enumerate(passages, offset)]
    questions = {
        item["ref"]: {
            "type": "noul",
            "instructions": {
                "candidateRef": item["ref"],
                "purpose": _PROBE["purpose"],
            },
            "criteria": _PROBE["criteria"],
        }
        for item in candidates
    }
    state = _encode({"query": query, "candidates": candidates})
    encoded = _encode({"model": model, "state": state, "questions": questions})
    body = encoded.encode()
    # Estimate the whole request, including JSON escaping and per-candidate
    # criteria. Allow one token per non-ASCII character and four ASCII per token.
    ascii_chars = len(encoded.encode("ascii", "ignore"))
    tokens = len(encoded) - ascii_chars + (ascii_chars + 3) // 4
    if len(body) > _MAX_REQUEST_BYTES or tokens > _JEV_CONTEXT_TOKENS:
        raise _BatchTooLarge
    return body, questions.keys()


def _batches(model, query, passages):
    """Pack complete candidates in retrieval order before any external dispatch."""
    try:
        return [_request(model, query, passages)]
    except _BatchTooLarge:
        pass
    batches = []
    start = 0
    batch = _request(model, query, passages[:1])
    for end in range(2, len(passages) + 1):
        try:
            batch = _request(model, query, passages[start:end], start)
        except _BatchTooLarge:
            batches.append(batch)
            start = end - 1
            batch = _request(model, query, passages[start:end], start)
    batches.append(batch)
    return batches


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_constant(value):
    raise ValueError


def _native_scores(body, model, refs):
    if not isinstance(body, str) or len(body.encode()) > _MAX_RESPONSE_BYTES:
        raise ValueError("invalid rerank body")
    payload = json.loads(body, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    if (
        not isinstance(payload, dict) or payload.keys() - {"model", "answers", "usage", "id"}
        or payload.get("model") != model
        or payload.get("id") is not None and not isinstance(payload["id"], str)
        or not isinstance(payload.get("answers"), dict) or payload["answers"].keys() != refs
    ):
        raise ValueError
    scores = []
    for ref in refs:
        answer = payload["answers"][ref]
        if (not isinstance(answer, dict) or answer.keys() != {"type", "noul"}
                or answer["type"] != "noul" or type(answer["noul"]) not in (int, float)
                or not 0 <= answer["noul"] <= 1):
            raise ValueError
        scores.append(float(answer["noul"]))

    def count(field, alternate):
        usage = payload.get("usage")
        if isinstance(usage, dict):
            value = usage.get(field, usage.get(alternate))
            if type(value) is int and 0 <= value < 2**63:
                return value
        return None

    return scores, {
        "inputTokens": count("input_tokens", "prompt_tokens"),
        "outputTokens": count("output_tokens", "completion_tokens"),
    }


def score_passages(
    *, endpoint: str, model: str, query: str, passages: list[str],
    authorize: Callable[[], DispatchGrant | None],
    started_at: float | None = None,
) -> list[float] | None:
    """Score one pool under a shared deadline. Authorization errors must propagate."""
    start = time.monotonic() if started_at is None else started_at
    deadline = start + _TIMEOUT_SECONDS

    def record(code, usage=None):
        logger.info(
            "material_relevance code=%s input_tokens=%s output_tokens=%s elapsed_ms=%d",
            code, (usage or {}).get("inputTokens"), (usage or {}).get("outputTokens"),
            (time.monotonic() - start) * 1000,
        )

    try:
        validate_model_endpoint(endpoint)
        if any(c in endpoint for c in ("?", "#", "\\")) or not endpoint.isprintable():
            raise ValueError
        httpx.URL(endpoint)
        batches = _batches(model, query, passages)
    except (ValueError, httpx.InvalidURL):
        record("invalid_request")
        return None

    @model_database_operation
    def grant():
        current = authorize()
        if current is None:
            return None
        if (type(current) is not DispatchGrant or type(current.token) is not str or not current.token.strip()
                or type(current.authority) is not dict or not current.authority):
            raise KnowledgeError("material_search_refresh_required")
        # All authority fields are scalars. Snapshot them even if a caller reuses its dict.
        return DispatchGrant(current.token, current.authority.copy())

    scores = []
    for body, refs in batches:
        if time.monotonic() >= deadline:
            record("timeout")
            return None
        initial = grant()
        if initial is None:
            record("unavailable")
            return None
        # Wait for the SDK process to be ready before the final lookup.
        # Only the token and the prepared batch cross this private pipe.
        def permit():
            if grant() != initial:
                raise KnowledgeError("material_search_refresh_required")
            return initial.token

        try:
            raw = rerank(endpoint, body.decode(), deadline - time.monotonic(), permit)
            if time.monotonic() >= deadline:
                raise TimeoutError
        except TimeoutError:
            record("timeout")
            return None
        except ModelProviderError:
            record("transport_error")
            return None
        try:
            batch_scores, usage = _native_scores(raw, model, refs)
        except (ValueError, RecursionError):
            record("invalid_response")
            return None
        scores.extend(batch_scores)
        record("ok", usage)
    return scores
