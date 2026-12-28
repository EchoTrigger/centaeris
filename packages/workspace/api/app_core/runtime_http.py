"""Runtime JSON transport; callers own error policy and response validation."""
from base64 import urlsafe_b64encode
import hmac
import json
import secrets
import urllib.request

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings


def seal_model_payload(payload: dict, *, schema: str, domain: bytes, aad: bytes) -> dict:
    key = hmac.digest(
        settings.AGENT_RUN_AUTHORIZATION_SIGNING_KEY.encode("utf-8"), domain + aad, "sha256"
    )
    nonce = secrets.token_bytes(12)
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
    return {
        "schema": schema,
        "nonce": urlsafe_b64encode(nonce).rstrip(b"=").decode("ascii"),
        "ciphertext": urlsafe_b64encode(ciphertext).rstrip(b"=").decode("ascii"),
    }


def request_json(path: str, body: dict | None = None, *, timeout: float):
    headers = {"X-Internal-Token": settings.INTERNAL_API_TOKEN}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"{settings.RUNTIME_URL.rstrip('/')}{path}",
        data=None if body is None else json.dumps(body, separators=(",", ":")).encode(),
        headers=headers,
        method="GET" if body is None else "POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())
