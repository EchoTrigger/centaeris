"""Data that can cross from a protocol adapter into the account service."""
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class IdentitySource:
    provider_id: str
    display_name: str
    protocol: str
    owner: str
    fingerprint: str
    revision: str
    allowed_attributes: frozenset[str] = frozenset()


class SsoRejected(Exception):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    provider_id: str
    subject: str = field(repr=False)
    display_name: str = field(repr=False)
    capabilities: frozenset[str]
    attributes: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    upstream_session_id: str | None = field(default=None, repr=False)
