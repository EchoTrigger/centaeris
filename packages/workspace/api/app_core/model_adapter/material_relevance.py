"""Build complete Jev batches and authorize them at dispatch."""

import asyncio
from base64 import urlsafe_b64encode
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass, field
import hmac
import json
import logging
from pathlib import Path
import secrets
import time

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings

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
    via_worker: bool = False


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


def _scores(payload, model, refs):
    if (
        not isinstance(payload, dict)
        or payload.keys() != {"schema", "model", "scores", "inputTokens", "outputTokens"}
        or payload["schema"] != "runtime.material_rerank.result.v1"
        or payload["model"] != model
        or not isinstance(payload["scores"], dict)
        or payload["scores"].keys() != refs
        or any(type(score) not in (int, float) or not 0 <= score <= 1 for score in payload["scores"].values())
        or any(n is not None and (type(n) is not int or not 0 <= n < 2**63)
               for n in (payload["inputTokens"], payload["outputTokens"]))
    ):
        raise ValueError
    return [float(payload["scores"][ref]) for ref in refs]


def _native_scores(body, model, refs):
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


def _seal(payload):
    schema = "workspace.material_rerank.sealed.v1"
    key = hmac.digest(settings.AGENT_RUN_AUTHORIZATION_SIGNING_KEY.encode(), schema.encode(), "sha256")
    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(key).encrypt(nonce, _encode(payload).encode(), schema.encode())
    return {
        "schema": schema, "nonce": urlsafe_b64encode(nonce).decode(),
        "ciphertext": urlsafe_b64encode(ciphertext).decode(),
    }


async def _post(client, suffix, sealed, remaining):
    headers = {"X-Internal-Token": settings.INTERNAL_API_TOKEN, "Accept-Encoding": "identity"}
    target = settings.RUNTIME_URL.rstrip("/") + "/internal/material-rerank" + suffix
    async with asyncio.timeout(remaining):
        async with client.stream("POST", target, headers=headers, json=sealed) as response:
            if response.status_code in (401, 403, 409):
                raise KnowledgeError("material_search_refresh_required")
            if response.status_code != 200:
                return response.status_code, None
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ValueError
            data = bytearray()
            async with aclosing(response.aiter_raw()) as chunks:
                async for chunk in chunks:
                    if len(data) + len(chunk) > _MAX_RESPONSE_BYTES:
                        raise ValueError
                    data.extend(chunk)
            return response.status_code, data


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
        url = httpx.URL(endpoint)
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
        return DispatchGrant(current.token, current.authority.copy(), via_worker=current.via_worker)

    scores = []
    loop = client = None

    def exchange(suffix, sealed):
        nonlocal client, loop
        try:
            # Reuse the prepared connection. The short-lived dispatch permit
            # must not spend its lifetime initializing another transport.
            if client is None:
                loop = asyncio.new_event_loop()
                client = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=None)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            status, data = loop.run_until_complete(_post(client, suffix, sealed, remaining))
            if time.monotonic() >= deadline:
                raise TimeoutError
            if status != 200:
                record(f"http_{status}")
                return None
            value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (TimeoutError, httpx.TimeoutException):
            record("timeout")
        except (httpx.HTTPError, httpx.InvalidURL, OSError):
            record("transport_error")
        except (ValueError, RecursionError):
            record("invalid_response")
        return None

    try:
        for body, refs in batches:
            if time.monotonic() >= deadline:
                record("timeout")
                return None
            initial = grant()
            if initial is None:
                record("unavailable")
                return None
            if initial.via_worker:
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
                continue

            now = time.time_ns() // 1_000_000
            deadline_ms = now + int((deadline - time.monotonic()) * 1000)
            batch = _seal({
                "endpoint": str(url), "body": body.decode(), "issuedAtMs": now, "deadlineMs": deadline_ms,
            })
            ready = exchange("/prepare", batch)
            if ready is None:
                return None
            if (ready.keys() != {"schema", "requestNonce", "challenge"}
                    or ready["schema"] != "runtime.material_rerank.ready.v1"
                    or ready["requestNonce"] != batch["nonce"]
                    or not isinstance(ready["challenge"], str) or len(ready["challenge"]) != 32):
                raise KnowledgeError("material_search_refresh_required")

            # Re-enter the original synchronous access context only after Runtime
            # has prepared the exact batch. Never send credentials in the first hop.
            if grant() != initial:
                raise KnowledgeError("material_search_refresh_required")
            result = exchange("", _seal({
                "challenge": ready["challenge"], "requestNonce": batch["nonce"],
                "bearerToken": initial.token, "authority": initial.authority,
                "issuedAtMs": time.time_ns() // 1_000_000,
                "deadlineMs": deadline_ms,
            }))
            if result is None:
                return None
            try:
                scores.extend(_scores(result, model, refs))
            except ValueError:
                record("invalid_response")
                return None
            record("ok", result)
    finally:
        if loop is not None:
            try:
                if client is not None:
                    loop.run_until_complete(client.aclose())
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()
    return scores
