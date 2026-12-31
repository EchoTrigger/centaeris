"""Worker-side group-rule evaluation. Never cache observations or decisions."""
from .identity_cel_advanced import compile_advanced
from .identity_cel_basic import BasicRule, evaluate_basic
from .identity_cel_contract import CelBatch, CelInvalid, CelUnavailable


def evaluate_batch(batch: CelBatch) -> tuple[bool, ...]:
    attributes = dict(batch.attributes)
    results = []
    for rule in batch.rules:
        if isinstance(rule, bytes):
            try:
                basic = BasicRule.model_validate_json(rule)
            except ValueError:
                raise CelInvalid("identity_group_batch_invalid") from None
            matched = evaluate_basic(basic, attributes, batch.allowed, batch.invalid)
        else:
            try:
                program = compile_advanced(rule, batch.allowed, batch.revision)
            except ValueError:
                raise CelInvalid("identity_group_expression_invalid") from None
            matched = program.evaluate(attributes, batch.invalid)
        if type(matched) is not bool:
            raise CelUnavailable("identity_group_evaluation_failed")
        results.append(matched)
    return tuple(results)
