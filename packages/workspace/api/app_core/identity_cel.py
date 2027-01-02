"""Worker-side group-rule evaluation. Never cache observations or decisions."""
from .identity_cel_advanced import compile_advanced
from .identity_cel_basic import evaluate_basic
from .identity_cel_contract import CelBatch, CelInvalid, CelUnavailable
from .identity_mapping import GroupConditions


def _binding(value):
    # Rule constants are safe integers. Out-of-int64 facts cannot equal any
    # constant, but the field still exists and other list elements can match.
    if isinstance(value, tuple):
        return [_binding(item) for item in value]
    if type(value) is int and not -(2**63) <= value < 2**63:
        return None
    return value


def evaluate_batch(batch: CelBatch) -> tuple[bool, ...]:
    attributes = {name: _binding(value) for name, value in batch.attributes}
    usable = batch.allowed - batch.invalid
    results = []
    for rule in batch.rules:
        if isinstance(rule, bytes):
            try:
                basic = GroupConditions.model_validate_json(rule)
            except ValueError:
                raise CelInvalid("identity_group_batch_invalid") from None
            matched = evaluate_basic(basic, attributes, usable)
        else:
            try:
                program = compile_advanced(rule, batch.allowed, batch.revision, stored=batch.stored)
            except ValueError:
                raise CelInvalid("identity_group_expression_invalid") from None
            matched = program is not None and program.evaluate(attributes, batch.invalid)
        if type(matched) is not bool:
            raise CelUnavailable("identity_group_evaluation_failed")
        results.append(matched)
    return tuple(results)
