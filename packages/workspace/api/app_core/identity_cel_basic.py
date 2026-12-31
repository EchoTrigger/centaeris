"""Compile basic group conditions to CEL with per-evaluation data bindings."""
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .identity_contract import AttributePath, attribute_value
from .identity_mapping import AttributeCondition, Code


class LengthAtMost(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    attribute: AttributePath
    operator: Literal["lengthAtMost"]
    values: list[Annotated[Code, Field(gt=0)]] = Field(min_length=1, max_length=1, repr=False)


Condition = Annotated[AttributeCondition | LengthAtMost, Field(discriminator="operator")]


class BasicRule(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    match: Literal["all", "any"]
    conditions: list[Condition] = Field(min_length=1, max_length=16)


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
            "lengthAtMost": f"type({field}) == string && size({field}) <= {value}",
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


def _binding(value):
    # Rule constants are safe integers. Out-of-int64 facts cannot equal any
    # constant, but the field still exists and other list elements can match.
    if isinstance(value, tuple):
        return [_binding(item) for item in value]
    if type(value) is int and not -(2**63) <= value < 2**63:
        return None
    return value


def evaluate_basic(rule: BasicRule, attributes: dict, allowed: frozenset[str], invalid: frozenset[str]) -> bool:
    keys = [condition.attribute for condition in rule.conditions]
    names = set(keys)
    if not names <= allowed or names & invalid:
        return False
    fields = {}
    for name in names:
        if name in attributes:
            value = attribute_value(attributes[name])
            if value is None:
                return False
            fields[name] = _binding(value)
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
