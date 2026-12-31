"""Worker-side group-rule evaluation. Never cache observations or decisions."""
from .identity_cel_advanced import compile_advanced
from .identity_cel_basic import BasicRule, evaluate_basic
from .identity_cel_contract import CelBatch, CelInvalid, CelUnavailable


def _advanced(source, batch):
    try:
        return compile_advanced(source, batch.allowed, batch.revision)
    except ValueError:
        raise CelInvalid("identity_group_expression_invalid") from None


def referenced_fields(batch: CelBatch) -> tuple[frozenset[str], ...]:
    """Derive the projection from checked CEL, without receiving an observation."""
    if batch.attributes or batch.invalid or any(type(rule) is not str for rule in batch.rules):
        raise CelInvalid("identity_group_batch_invalid")
    return tuple(_advanced(rule, batch).fields for rule in batch.rules)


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
            matched = _advanced(rule, batch).evaluate(attributes, batch.invalid)
        if type(matched) is not bool:
            raise CelUnavailable("identity_group_evaluation_failed")
        results.append(matched)
    return tuple(results)
