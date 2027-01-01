"""Data allowed to cross into a group-rule evaluator. No native runtime import here."""
from dataclasses import dataclass, field, replace

from .identity_contract import IdentityAttributeValue, IdentitySource, VerifiedIdentity, attribute_value
from .identity_mapping import GroupConditions


class CelInvalid(ValueError):
    """A rule or batch cannot be evaluated under the current policy."""


class CelUnavailable(RuntimeError):
    """The evaluator could not supply a complete, valid answer."""


_INVALID = "identity_group_batch_invalid"
_MAX_BYTES = 4 * 1024 * 1024


def _value_bytes(value):
    if isinstance(value, tuple):
        return sum(_value_bytes(item) + 1 for item in value)
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    return 1 + (value.bit_length() + 7) // 8


@dataclass(frozen=True, slots=True, repr=False)
class CelBatch:
    """One source observation, with results in the same order as the input rules."""

    # Basic configuration is a validated JSON snapshot, advanced input is CEL text.
    rules: tuple[bytes | str, ...]
    attributes: tuple[tuple[str, IdentityAttributeValue], ...]
    allowed: frozenset[str]
    revision: str
    invalid: frozenset[str] = field(default_factory=frozenset)
    stored: bool = False

    _part_ends: tuple[int, ...] = field(init=False)

    @classmethod
    def from_identity(cls, rules, principal: VerifiedIdentity, source: IdentitySource, *, stored=False):
        if principal.provider_id != source.provider_id:
            raise CelInvalid(_INVALID)
        try:
            snapshot = tuple(
                rule.model_dump_json().encode("utf-8") if isinstance(rule, GroupConditions) else rule
                for rule in rules
            )
        except ValueError:
            raise CelInvalid(_INVALID) from None
        return cls(snapshot, principal.attributes, source.allowed_attributes,
                   source.revision, principal.invalid_attributes, stored=stored)

    def parts(self):
        """Keep each submission bounded without truncating a large set of valid rules."""
        start = 0
        for end in self._part_ends:
            yield self if end - start == len(self.rules) else replace(self, rules=self.rules[start:end])
            start = end

    def __post_init__(self):
        if (type(self.stored) is not bool or type(self.rules) is not tuple or not 1 <= len(self.rules) <= 512
                or type(self.attributes) is not tuple or len(self.attributes) > 32
                or type(self.allowed) is not frozenset or len(self.allowed) > 32
                or type(self.invalid) is not frozenset or not self.invalid <= self.allowed
                or not isinstance(self.revision, str) or not 1 <= len(self.revision) <= 64
                or any(not isinstance(key, str) or not 1 <= len(key) <= 128 for key in self.allowed)):
            raise CelInvalid(_INVALID)
        seen = set()
        try:
            size = _value_bytes(self.revision) + sum(_value_bytes(k) for k in self.allowed)
            for name, value in self.attributes:
                if (name in seen or name not in self.allowed or name in self.invalid
                        or attribute_value(value) != value or value is None):
                    raise CelInvalid(_INVALID)
                seen.add(name)
                size += _value_bytes(value)
            remaining = capacity = _MAX_BYTES - size
            ends = []
            for index, rule in enumerate(self.rules):
                if type(rule) is bytes:
                    length = len(rule)
                elif type(rule) is str and 1 <= len(rule) <= 2048:
                    length = _value_bytes(rule)
                else:
                    raise CelInvalid(_INVALID)
                if not 0 < length <= capacity:
                    raise CelInvalid(_INVALID)
                if length > remaining:
                    ends.append(index)
                    remaining = capacity
                remaining -= length
            object.__setattr__(self, "_part_ends", (*ends, len(self.rules)))
        except (TypeError, ValueError):
            raise CelInvalid(_INVALID) from None
