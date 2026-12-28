"""Administrator-owned defaults for newly created execution environments."""
from typing import Literal

from django.db import transaction
from ninja import Router, Status
from pydantic import Field

from app_core.runtime_client import request_sandbox_status
from app_core.workspace_access import WORKSPACE_ADMIN_ROLES, locked_workspace_membership_for, workspace_membership_for
from .response_schema import COMMON_ERROR_RESPONSES
from .schema import ErrorResponse, StrictSchema
from .security import session_auth

router = Router(tags=["environment-settings"], by_alias=True)


class UpdateEnvironmentSettings(StrictSchema):
    network: Literal["disabled", "publicInternet"]


class EnvironmentSettings(UpdateEnvironmentSettings):
    sandbox_status: Literal["available", "unavailable", "unknown"]
    revision: int = Field(gt=0)


class EnvironmentSettingsValidationError(ErrorResponse):
    fields: list[str]


def _settings(workspace):
    return {
        "network": workspace.execution_network,
        "sandboxStatus": request_sandbox_status(),
        "revision": workspace.execution_settings_revision,
    }


@router.get("/workspaces/{workspace_id}/environment-settings", auth=session_auth,
            response={200: EnvironmentSettings} | COMMON_ERROR_RESPONSES)
def read_environment_settings(request, workspace_id: str):
    membership = workspace_membership_for(request.user, workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES)
    if membership is None:
        return Status(404, {"error": "workspace_not_found"})
    return _settings(membership.workspace)


@router.patch("/workspaces/{workspace_id}/environment-settings", auth=session_auth,
              response=COMMON_ERROR_RESPONSES | {
                  200: EnvironmentSettings, 400: ErrorResponse | EnvironmentSettingsValidationError})
def update_environment_settings(request, workspace_id: str, payload: UpdateEnvironmentSettings):
    with transaction.atomic():
        membership = locked_workspace_membership_for(request.user, workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES)
        if membership is None:
            return Status(404, {"error": "workspace_not_found"})
        workspace = membership.workspace
        if payload.network != workspace.execution_network:
            workspace.execution_network = payload.network
            workspace.execution_settings_revision += 1
            workspace.save(update_fields=["execution_network", "execution_settings_revision", "updatedAt"])
    return _settings(workspace)
