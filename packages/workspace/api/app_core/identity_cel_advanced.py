"""Compile string-only group rules against the CEL runtime's checked expression tree."""
from dataclasses import dataclass, field
from functools import lru_cache

from cel_expr_python import cel
from google.protobuf.any_pb2 import Any

from .identity_cel_proto import CheckedExpr


_ENV = cel.NewEnv(variables={"attributes": cel.Type.Map(cel.Type.STRING, cel.Type.STRING)})
_PATTERN = cel.NewEnv(variables={"pattern": cel.Type.STRING}).compile('matches("", pattern)')
_OVERLOADS = frozenset({
    "logical_and", "logical_or", "logical_not", "equals", "not_equals",
    "less_int64", "less_equals_int64", "greater_int64", "greater_equals_int64",
    "less_string", "less_equals_string", "greater_string", "greater_equals_string",
    "string_size", "size_string", "starts_with_string", "ends_with_string", "contains_string",
    "matches", "matches_string", "index_map",
})
_INVALID = "identity_group_expression_invalid"
_FAILED = "identity_group_evaluation_failed"


def _valid_text(value):
    if type(value) is not str or not value.strip() or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _fields(program: cel.Expression) -> frozenset[str]:
    checked = CheckedExpr()
    if not Any.FromString(program.serialize()).Unpack(checked):
        raise RuntimeError(_FAILED)
    fields = set()
    pending = [checked.expr]
    count = 0
    while pending:
        node = pending.pop()
        count += 1
        if node.HasField("const_expr") and node.const_expr.WhichOneof("constant_kind") in {
            "string_value", "int64_value", "bool_value",
        }:
            continue
        if not node.HasField("call_expr"):
            raise ValueError(_INVALID)
        call = node.call_expr
        overloads = checked.reference_map[node.id].overload_id
        if len(overloads) != 1 or overloads[0] not in _OVERLOADS:
            raise ValueError(_INVALID)
        if overloads[0] == "index_map":
            # The map itself may only occur as the receiver of a literal-key lookup.
            receiver, key = call.args
            if receiver.ident_expr.name != "attributes" or not key.const_expr.HasField("string_value"):
                raise ValueError(_INVALID)
            fields.add(key.const_expr.string_value)
            count += 2
            continue
        if overloads[0] in {"matches", "matches_string"}:
            # CEL can mask a malformed pattern in a short-circuited branch.
            pattern = call.args[-1].const_expr
            if (not pattern.HasField("string_value")
                    or _PATTERN.eval(data={"pattern": pattern.string_value}).type() != cel.Type.BOOL):
                raise ValueError(_INVALID)
        if call.HasField("target"):
            pending.append(call.target)
        pending.extend(call.args)
    if not fields or count > 96:
        raise ValueError(_INVALID)
    return frozenset(fields)


@dataclass(frozen=True, slots=True)
class AdvancedRule:
    fields: frozenset[str]
    _program: cel.Expression = field(repr=False)

    def evaluate(self, attributes: dict, invalid: frozenset[str]) -> bool:
        if self.fields & invalid:
            return False
        values = {}
        for name in self.fields:
            value = attributes.get(name)
            if not _valid_text(value):
                return False
            values[name] = value
        try:
            result = self._program.eval(data={"attributes": values})
            if result.type() == cel.Type.BOOL:
                matched = result.plain_value()
                if type(matched) is bool:
                    return matched
        except (RuntimeError, ValueError, TypeError, OverflowError):
            raise RuntimeError(_FAILED) from None
        raise RuntimeError(_FAILED)


@lru_cache(maxsize=2048)
def compile_advanced(source: str, allowed: frozenset[str], revision: str, *, stored=False) -> AdvancedRule | None:
    """Cache only the checked program, scoped to the source revision and field policy."""
    if not _valid_text(source) or len(source) > 2048:
        raise ValueError(_INVALID)
    try:
        program = _ENV.compile(source)
    except (RuntimeError, ValueError, TypeError, OverflowError):
        raise ValueError(_INVALID) from None
    if program.return_type() != cel.Type.BOOL:
        raise ValueError(_INVALID)
    fields = _fields(program)
    if not fields <= allowed:
        # A source can narrow its allowlist after a valid rule was activated.
        # Deny only that saved rule, even if CEL could short-circuit the lookup.
        if stored:
            return None
        raise ValueError(_INVALID)
    return AdvancedRule(fields, program)
