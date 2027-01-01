"""Compile basic group conditions to CEL with per-evaluation data bindings."""
from functools import lru_cache

from .identity_mapping import GroupConditions


@lru_cache(maxsize=2048)
def _program(match: str, operators: tuple[str, ...]):
    # Load the native runtime only after the worker has applied its resource limits.
    from cel_expr_python import cel

    terms = []
    for index, operator in enumerate(operators):
        key, value = f"keys[{index}]", f"values[{index}]"
        field = f"fields[{key}]"
        predicate = {
            "equals": f"{field} == {value}",
            "in": f"{field} in {value}",
            "contains": f"type({field}) == list && {value} in {field}",
            "exists": "",
        }[operator]
        present = f"{key} in fields"
        terms.append(f"({present} && {predicate})" if predicate else f"({present})")

    env = cel.NewEnv(variables={
        "fields": cel.Type.Map(cel.Type.STRING, cel.Type.DYN),
        "keys": cel.Type.List(cel.Type.STRING),
        "values": cel.Type.List(cel.Type.DYN),
    })
    program = env.compile({"all": " && ", "any": " || "}[match].join(terms))
    if program.return_type() != cel.Type.BOOL:
        raise ValueError("identity_cel_evaluation_failed")
    return program


def evaluate_basic(rule: GroupConditions, attributes: dict, usable: frozenset[str]) -> bool:
    names = rule.attributes
    if not names <= usable:
        return False
    fields = {name: attributes[name] for name in names if name in attributes}
    keys = [item.attribute for item in rule.conditions]
    values = [
        item.values if item.operator == "in" else item.values[0] if item.values else None
        for item in rule.conditions
    ]
    try:
        program = _program(rule.match, tuple(item.operator for item in rule.conditions))
        result = program.eval(data={"fields": fields, "keys": keys, "values": values})
        if result.type() == program.return_type():
            matched = result.plain_value()
            if type(matched) is bool:
                return matched
    except Exception:
        # Native evaluation diagnostics can include identity values.
        raise ValueError("identity_cel_evaluation_failed") from None
    raise ValueError("identity_cel_evaluation_failed")
