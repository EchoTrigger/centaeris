"""Wire types for workspace model access. Empty custom audiences grant no use."""

from pydantic import Field

from .schema import StrictSchema


class AccessGroup(StrictSchema):
    id: str
    name: str


class Audience(StrictSchema):
    all_members: bool
    group_ids: list[str]


class InitialModelAccess(StrictSchema):
    chat: Audience
    title: Audience


class ChangeModelAccess(InitialModelAccess):
    revision: int = Field(ge=1)


class ModelAccessResponse(ChangeModelAccess):
    requires_review: bool
