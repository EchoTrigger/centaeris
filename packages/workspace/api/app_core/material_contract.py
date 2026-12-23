"""Shared Workspace material evidence contracts; no runtime or transport dependency."""

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .note_content import ContentSource


MATERIAL_SCOPES = ("all", "library", "attached", "shared")
MAX_READ_BYTES = 50 * 1024
MAX_READ_LINES = 2_000


class KnowledgeError(RuntimeError):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class BoundInput:
    resolved: dict
    content_source: "ContentSource | None"
    owner: object
    input_identity: dict
    representation_id: str
    is_attachment: bool = False


def sha256_bytes(value: bytes) -> str:
    return f"sha256:{hashlib.sha256(value).hexdigest()}"
