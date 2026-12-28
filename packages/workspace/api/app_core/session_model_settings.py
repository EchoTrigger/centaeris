"""Bind each new run to an authorized Workspace model and thinking mode."""
from .chat_policy import member_policy, sole_chat_model
from .model_access import selectable_models
from .models import ModelConfig, validate_thinking_mode
from .runtime_contract import require_opaque_ref


class SessionModelSettingsError(ValueError):
    pass


def selected_session_model(workspace_id, model_config_ref, thinking_mode, *, user_id):
    model, mode, _ = session_selection(
        workspace_id, model_config_ref, thinking_mode, user_id=user_id, include_sources=False,
    )
    return model, mode


def session_selection(workspace_id, model_config_ref, thinking_mode, *, user_id,
                      source_ids=None, use_default_sources=False, allow_sole_model=False, include_sources=True):
    policy = member_policy(workspace_id, user_id, include_sources=include_sources)
    if policy:
        if policy.blocked and not (model_config_ref and policy.can_choose_alternative):
            raise SessionModelSettingsError("chat_policy_unavailable")
        if not policy.allow_source_switch and source_ids is not None:
            raise SessionModelSettingsError("chat_policy_locked")
        if not policy.allow_switch and (
            model_config_ref not in (None, policy.model.pk) or thinking_mode not in (None, policy.mode)
        ):
            raise SessionModelSettingsError("chat_policy_locked")
        if policy.model and model_config_ref in (None, policy.model.pk):
            model_config_ref = policy.model.pk
            if thinking_mode is None:
                thinking_mode = policy.mode
    elif allow_sole_model and model_config_ref is None and thinking_mode is None:
        model = sole_chat_model(selectable_models(workspace_id, user_id))
        if model:
            return model, model.thinkingMode, tuple(source_ids or ())
    if model_config_ref is None:
        raise SessionModelSettingsError("request_invalid")
    try:
        require_opaque_ref("modelConfigRef", model_config_ref)
        model = selectable_models(workspace_id, user_id).get(pk=model_config_ref)
    except (ValueError, ModelConfig.DoesNotExist) as error:
        raise SessionModelSettingsError("model_not_found") from error
    mode = model.thinkingMode
    if thinking_mode is not None:
        try:
            validate_thinking_mode(thinking_mode)
        except ValueError as error:
            raise SessionModelSettingsError("model_thinking_mode_unsupported") from error
        if thinking_mode not in model.thinkingModes:
            raise SessionModelSettingsError("model_thinking_mode_unsupported")
        mode = thinking_mode
    if policy and (use_default_sources or not policy.allow_source_switch):
        return model, mode, policy.source_ids
    return model, mode, tuple(source_ids or ())
