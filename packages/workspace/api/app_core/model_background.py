"""Short, independent SDK calls. No Agent loop, durable prompts or quota leases."""
import atexit
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
from threading import Timer
from time import monotonic, time_ns

from django.conf import settings
from django.db import connection

from .credentials import CredentialDecryptionError, decrypt_credential_secret
from .model_adapter.common import (
    ModelProviderError, credential_for_model, model_database_operation, release_model_connection,
    provider_client_options, resolve_model_route,
)

_SCRIPT = Path(__file__).resolve().parents[2] / "agent-worker" / "dist" / "background.js"
# Keep one idle SDK process warm. Concurrent calls never queue behind a provider.
_idle = queue.LifoQueue(maxsize=1)


def _close(child):
    child.kill()
    child.wait()
    child.stdin.close()
    child.stdout.close()


@atexit.register
def _shutdown():
    try:
        _close(_idle.get_nowait())
    except queue.Empty:
        pass


def _client():
    try:
        child = _idle.get_nowait()
        if child.poll() is None:
            return child, False
        _close(child)
    except queue.Empty:
        pass
    node = shutil.which("node")
    if not node or not _SCRIPT.is_file():
        raise ModelProviderError("provider_unavailable")
    return subprocess.Popen(
        [node, str(_SCRIPT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "NODE_EXTRA_CA_CERTS") if k in os.environ},
    ), True


def _call(operation, timeout, prepare, *, before_dispatch=None):
    deadline = monotonic() + timeout
    child, started = _client()
    alarm = Timer(max(0, deadline - monotonic()), child.kill)
    alarm.start()
    try:
        if started and child.stdout.readline(16) != b"ready\n":
            raise ModelProviderError("provider_unavailable")
        body = prepare()
        remaining = int((deadline - monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError
        payload = dict(body, operation=operation, timeout=remaining)

        def exchange(data):
            try:
                child.stdin.write(data + b"\n")
                child.stdin.flush()
                raw = child.stdout.readline(16 * 1024 * 1024)
                if not raw.endswith(b"\n"):
                    raise ValueError
                return raw
            except (OSError, ValueError):
                if monotonic() >= deadline:
                    raise TimeoutError from None
                raise ModelProviderError("provider_unavailable") from None

        raw = exchange(json.dumps(payload).encode())
        if raw == b"dispatch\n" and before_dispatch is not None:
            before_dispatch()
            raw = exchange(b"authorized")
        try:
            result = json.loads(raw)
        except ValueError:
            raise ModelProviderError("provider_unavailable") from None
        alarm.cancel()
        alarm.join()
        try:
            _idle.put_nowait(child)
            child = None
        except queue.Full:
            pass
        if result.get("error"):
            raise ModelProviderError(result["error"], result.get("status"))
        return result
    finally:
        alarm.cancel()
        if child is not None:
            _close(child)


def rerank(endpoint, body, timeout, authorize):
    def prepare():
        token = authorize()
        return dict(baseUrl=endpoint, body=body, apiKey=token, issuedAtMs=time_ns() // 1_000_000)

    return _call("rerank", timeout, prepare)["body"]


def _key(credential):
    try:
        return decrypt_credential_secret(credential.encryptedSecret)
    except CredentialDecryptionError:
        raise ModelProviderError("provider_secret_decryption_failed") from None


def discover_models(provider, *, authorize):
    deadline = monotonic() + min(settings.MODEL_PROVIDER_TIMEOUT_SECONDS, 30)
    models, seen, cursor = {}, set(), None

    def page():
        # The caller locks and revalidates the actor, route and credential on every page.
        credential = authorize()
        # Return a pooled connection between pages. For an unpooled HTTP
        # request, reuse Django's request-scoped connection outside any lock.
        if connection.settings_dict["OPTIONS"].get("pool"):
            release_model_connection()
        return dict(api=provider.api, baseUrl=provider.apiBase, apiKey=_key(credential), cursor=cursor)

    while True:
        try:
            result = _call("discover", deadline - monotonic(), page)
        except (ModelProviderError, TimeoutError) as error:
            if isinstance(error, ModelProviderError) and error.reasonType.startswith("model_discovery_"):
                raise
            raise ModelProviderError("model_discovery_unavailable") from None
        for item in result["models"]:
            if models.setdefault(item["modelName"], item) != item:
                raise ModelProviderError("model_discovery_invalid_response")
        cursor = result.get("cursor")
        if len(models) > 10000 or cursor in seen or (cursor and len(seen) >= 31):
            raise ModelProviderError("model_discovery_invalid_response")
        if cursor is None:
            return list(models.values())
        seen.add(cursor)


def _route(model, session_id=None):
    api, base = resolve_model_route(model)
    credential = credential_for_model(model)
    headers = provider_client_options(model, title_session_id=session_id).get("default_headers", {})
    return dict(api=api, baseUrl=base, apiKey=_key(credential), headers=headers, model=model.modelName)


def diagnose(model):
    @model_database_operation
    def prepare():
        return dict(_route(model), maxOutputTokens=min(model.maxOutputTokens, 32))

    try:
        return _call("diagnostic", min(settings.MODEL_PROVIDER_TIMEOUT_SECONDS, 12), prepare)["status"]
    except TimeoutError:
        raise ModelProviderError("provider_timeout") from None


def title_request(job, model, instructions, timeout, authorize):
    def prepare():
        route = _route(model, job.session_id)
        authorize()
        release_model_connection()
        return dict(route, instructions=instructions, prompt=job.firstRun.prompt[:2048],
                    thinkingMode=job.thinkingMode, maxOutputTokens=min(model.maxOutputTokens, 256))

    return _call("title", timeout, prepare)["title"]