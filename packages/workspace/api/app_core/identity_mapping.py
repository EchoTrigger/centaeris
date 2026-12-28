"""Evaluate administrator-selected conditions against verified, allowlisted values."""
from typing import Annotated, Literal

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .identity_contract import AttributePath, VerifiedIdentity


Text = Annotated[str, Field(min_length=1, max_length=256)]
Code = Annotated[int, Field(ge=-(2**53 - 1), le=2**53 - 1)]


class AttributeCondition(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    attribute: AttributePath
    operator: Literal["equals", "in", "contains", "exists"]
    values: list[Text] | list[Code] = Field(max_length=64, repr=False)

    @model_validator(mode="after")
    def check_values(self):
        if self.operator == "exists":
            if self.values:
                raise ValueError("Existence takes no values")
        elif self.operator == "in":
            if not self.values or len(set(self.values)) != len(self.values):
                raise ValueError("Supply distinct values for membership")
        elif len(self.values) != 1:
            raise ValueError("Supply one value")
        if any(isinstance(v, str) and (not v.strip() or "\x00" in v) for v in self.values):
            raise ValueError("Invalid comparison text")
        return self

    def schema_fragment(self):
        if self.operator == "equals":
            constraint = {"const": self.values[0]}
        elif self.operator == "in":
            constraint = {"enum": self.values}
        elif self.operator == "contains":
            constraint = {"type": "array", "contains": {"const": self.values[0]}}
        else:
            return {"required": [self.attribute]}
        return {"required": [self.attribute], "properties": {self.attribute: constraint}}


class GroupConditions(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    match: Literal["all", "any"]
    conditions: list[AttributeCondition] = Field(min_length=1, max_length=16)

    @property
    def attributes(self):
        return frozenset(item.attribute for item in self.conditions)

    def matching_key(self):
        tests = frozenset(
            (item.attribute, item.operator, frozenset(item.values)) for item in self.conditions
        )
        return (self.match if len(tests) > 1 else None, tests)

    def matches(self, principal: VerifiedIdentity, allowed: frozenset[str]) -> bool:
        fields = self.attributes
        if not fields <= allowed or fields & principal.invalid_attributes:
            return False
        # Only generate a closed set of JSON Schema keywords. Never accept a schema from a request.
        keyword = "allOf" if self.match == "all" else "anyOf"
        validator = Draft202012Validator({keyword: [item.schema_fragment() for item in self.conditions]})
        return validator.is_valid({
            name: list(value) if isinstance(value, tuple) else value
            for name, value in principal.attributes if name in fields
        })
