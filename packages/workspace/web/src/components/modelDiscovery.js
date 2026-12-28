const TOKEN_MAX = 2_147_483_647;
export const SELECTION_MAX = 500;

const discoveryErrors = new Map([
  ["model_discovery_invalid_provider", "modelDiscovery.invalidProvider"],
  ["model_discovery_unauthorized", "modelErrors.authenticationFailed"],
  ["model_discovery_unsupported", "modelDiscovery.unsupported"],
  ["model_discovery_unavailable", "modelDiscovery.unavailable"],
  ["model_discovery_invalid_response", "modelDiscovery.invalidResponse"],
  ["model_discovery_invalid_selection", "modelDiscovery.invalidSelection"],
  ["model_discovery_stale", "modelDiscovery.stale"],
  ["model_access_invalid", "workspaceGroupsRoute.accessChanged"],
  ["model_access_changed", "workspaceGroupsRoute.accessChanged"],
  ["model_access_missing", "workspaceGroupsRoute.accessChanged"],
  ["model_provider_not_found", "modelDiscovery.notFound"],
  ["workspace_not_found", "modelDiscovery.notFound"],
]);

export function discoveryError(error, fallback) {
  return discoveryErrors.get(error?.message) || fallback;
}

function validLimit(value) {
  return Number.isInteger(value) && value > 0 && value <= TOKEN_MAX;
}

function validModel(model) {
  return model && Object.keys(model).length === 8
    && typeof model.modelName === "string" && model.modelName.trim()
    && typeof model.displayName === "string" && model.displayName.trim()
    && typeof model.configured === "boolean" && typeof model.snapshot === "string" && model.snapshot
    && Array.isArray(model.thinkingModes) && model.thinkingModes.every(mode => typeof mode === "string")
    && (model.thinkingMode === null || model.thinkingModes.includes(model.thinkingMode))
    && (model.contextTokens === null || validLimit(model.contextTokens))
    && (model.maxOutputTokens === null || validLimit(model.maxOutputTokens))
    && (model.contextTokens === null || model.maxOutputTokens === null || model.maxOutputTokens < model.contextTokens);
}

export function discoveredModels(result) {
  const models = result?.models;
  if (!Array.isArray(models) || Object.keys(result).length !== 1 || !models.every(validModel)
    || new Set(models.map(model => model.modelName)).size !== models.length) {
    throw new Error("model_discovery_invalid_response");
  }
  return models;
}

export function importSelection(model, limits) {
  const item = { modelName: model.modelName, snapshot: model.snapshot };
  for (const key of ["contextTokens", "maxOutputTokens"]) {
    if (model[key] !== null) continue;
    if (!/^\d+$/.test(limits[key]) || !validLimit(Number(limits[key]))) return null;
    item[key] = Number(limits[key]);
  }
  if ((model.maxOutputTokens ?? item.maxOutputTokens) >= (model.contextTokens ?? item.contextTokens)) return null;
  return item;
}

export function confirmedImport(result, selected) {
  if (!Array.isArray(result?.added) || !Array.isArray(result.existing) || Object.keys(result).length !== 2) return false;
  const names = [...result.added, ...result.existing];
  return names.length === selected.size && new Set(names).size === names.length
    && names.every(name => selected.has(name));
}
