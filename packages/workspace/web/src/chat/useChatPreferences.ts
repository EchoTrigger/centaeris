import { useCallback, useEffect, useEffectEvent, useRef, useState } from "react";
import { apiResponse, jsonOptions } from "../api";
import { readModelThinkingMode, readPreferredModelIdentity } from "../preferences";
import { MAX_CHAT_SOURCE_IDS, readLegacySourceIds } from "../shell/workspaceChatState";

type Model = { id: string; providerId: string; modelName: string; thinkingModes?: string[] };
type Choices = { modelConfigRef: string | null; thinkingMode: string | null; sourceIds: string[] | null };
type Preferences = Choices & {
  revision: number;
  unavailableSourceCount: number;
  modelUnavailable: boolean;
  effective: Choices & { allowModelSwitch: boolean; allowSourceSwitch: boolean; sourceIds: string[] };
};
type Selection = {
  scope: string;
  models: Model[];
  choices: Preferences;
  saving: boolean;
  change: (patch: Partial<Choices>) => void;
};

const nullableString = (s: unknown) => s === null || (typeof s === "string" && s.length > 0);
function validChoices(value: Choices) {
  const ids = value?.sourceIds;
  return nullableString(value?.modelConfigRef) && nullableString(value?.thinkingMode) &&
    (ids === null || (Array.isArray(ids) && ids.length <= MAX_CHAT_SOURCE_IDS &&
      new Set(ids).size === ids.length && ids.every(id => typeof id === "string" && id.length > 0)));
}

async function preferences(path: string, options: RequestInit): Promise<Preferences> {
  const data = await (await apiResponse(path, options)).json();
  const effective = data?.effective;
  if (!validChoices(data) || Object.keys(data).sort().join() !==
      "effective,modelConfigRef,modelUnavailable,revision,sourceIds,thinkingMode,unavailableSourceCount" ||
      !Number.isSafeInteger(data.revision) || data.revision < 0 || typeof data.modelUnavailable !== "boolean" ||
      !validChoices(effective) || Object.keys(effective).sort().join() !== "allowModelSwitch,allowSourceSwitch,modelConfigRef,sourceIds,thinkingMode" ||
      effective.sourceIds === null || typeof effective.allowModelSwitch !== "boolean" ||
      typeof effective.allowSourceSwitch !== "boolean" || (!effective.allowSourceSwitch && (data.sourceIds !== null || data.unavailableSourceCount)) ||
      (!effective.allowModelSwitch && (!effective.modelConfigRef || data.modelConfigRef || data.thinkingMode)) ||
      !Number.isSafeInteger(data.unavailableSourceCount) || data.unavailableSourceCount < 0 ||
      data.unavailableSourceCount + effective.sourceIds.length > MAX_CHAT_SOURCE_IDS) {
    throw new Error("chat_preferences_invalid");
  }
  return data;
}

// An inaccessible source has no visible ID. Keep one removable chip until the user drops it.
export const UNAVAILABLE_SOURCE = "!unavailable";

export function useChatPreferences(userId: string, workspaceId: string, version: number, visible: boolean,
  draftKey: string, onError: (key: string) => void) {
  const [result, setResult] = useState<Selection | null>(null);
  const [reload, setReload] = useState(0);
  const scope = JSON.stringify([userId, workspaceId, version, reload]);
  const imported = useRef("");
  const current = result?.scope === scope ? result : null;
  const report = useEffectEvent(onError);
  const legacySources = useEffectEvent(() => readLegacySourceIds(userId, workspaceId, draftKey));
  const refresh = useCallback(() => setReload(n => n + 1), []);

  useEffect(() => {
    if (!visible) {
      setResult(null);
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    const path = "/api/workspaces/" + encodeURIComponent(workspaceId) + "/chat-preferences";
    const key = "centaeris:chat-preferences:v1:" + JSON.stringify([userId, workspaceId]);
    let models: Model[] = [];
    let saved: Preferences;
    let next: Partial<Choices> | null = null;
    let saving = false;
    let writing: Partial<Choices> | null = null;
    let needsRefresh = false;

    function publish(choices: Preferences) {
      setResult({ scope, models, choices, saving, change });
    }

    // Serialize edits so two quick chip changes cannot race with the same revision.
    async function flush() {
      saving = true;
      try {
        while (next && !signal.aborted) {
          const edit: Partial<Choices> = next;
          writing = edit;
          next = null;
          const result = await preferences(path, { ...jsonOptions("PATCH", { revision: saved.revision, ...edit }), signal });
          if (signal.aborted) return;
          if (result.revision <= saved.revision) throw new Error("chat_preferences_invalid");
          writing = null;
          saved = result;
          try { localStorage.setItem(key, String(saved.revision)); } catch { /* Storage is optional. */ }
        }
        if (signal.aborted) return;
        saving = false;
        if (needsRefresh) refresh();
        else publish(saved);
      } catch {
        if (signal.aborted) return;
        report("appRoute.theActionCouldNotBeCompletedPleaseTryAgain");
        refresh();
      }
    }

    function change(patch: Partial<Choices>) {
      if (signal.aborted || (!saved.effective.allowModelSwitch && "modelConfigRef" in patch)
        || (!saved.effective.allowSourceSwitch && "sourceIds" in patch)) return;
      next = { ...next, ...patch };
      const pending = { ...writing, ...next };
      const choices = { ...saved, ...pending, unavailableSourceCount: pending.sourceIds ? 0 : saved.unavailableSourceCount,
        effective: { ...saved.effective, ...pending, sourceIds: pending.sourceIds ?? saved.effective.sourceIds } };
      setResult({ scope, models, choices, saving: true, change });
      if (!saving) void flush();
    }

    async function load() {
      try {
        saved = await preferences(path, { signal });
        if (signal.aborted) return;
        if (saved.effective.allowModelSwitch) {
          const catalog = await (await apiResponse("/api/models?workspaceId=" + encodeURIComponent(workspaceId), { signal })).json();
          if (signal.aborted) return;
          models = catalog.models;
          if (!Array.isArray(models) || (saved.effective.modelConfigRef &&
            !models.some(model => model.id === saved.effective.modelConfigRef))) throw new Error("model_not_found");
        }
        if (saved.modelUnavailable && saved.effective.allowModelSwitch) report("appRoute.modelListChangedSelectModel");
        if (saved.revision === 0 && !saved.modelUnavailable && !saved.unavailableSourceCount) {
          const sourceIds = saved.effective.allowSourceSwitch ? legacySources() : null;
          const preferred = readPreferredModelIdentity(userId, workspaceId);
          const model = !saved.effective.modelConfigRef &&
            models.find(item => JSON.stringify([item.providerId, item.modelName]) === preferred);
          if (imported.current === key) {
            // An unsuccessful first import must not broaden the user's library scope.
            // Keep the prior selection explicit until the user amends it.
            if (sourceIds) {
              saved.sourceIds = sourceIds;
              saved.effective.sourceIds = sourceIds;
            }
          } else if (model || sourceIds) {
            imported.current = key;
            change({ ...(sourceIds && { sourceIds }), ...(model && { modelConfigRef: model.id, thinkingMode: readModelThinkingMode(userId, workspaceId, model) || null }) });
            return;
          }
        }
        publish(saved);
      } catch {
        if (!signal.aborted) {
          setResult(null);
          report("appRoute.theActionCouldNotBeCompletedPleaseTryAgain");
        }
      }
    }
    function invalidate(event: Event) {
      if (event.type === "storage" && (event as StorageEvent).key !== key) return;
      if (saving) needsRefresh = true;
      else refresh();
    }
    void load();
    window.addEventListener("focus", invalidate);
    window.addEventListener("storage", invalidate);
    return () => {
      controller.abort();
      window.removeEventListener("focus", invalidate);
      window.removeEventListener("storage", invalidate);
    };
  }, [scope, visible, userId, workspaceId, refresh]);

  const effective = current?.choices.effective;
  const ids = effective?.allowSourceSwitch ? effective.sourceIds : [];
  return {
    refresh,
    ready: Boolean(current && !current.saving),
    models: current?.models ?? [],
    modelId: effective?.modelConfigRef ?? "",
    thinkingMode: effective?.thinkingMode ?? "",
    allowModelSwitch: effective?.allowModelSwitch ?? false,
    allowSourceSwitch: effective?.allowSourceSwitch ?? false,
    // The picker shows effective values. Only send personal selections so
    // each accepted turn can inherit the latest group settings.
    selection: {
      modelId: current?.choices.modelConfigRef ?? null,
      thinkingMode: current?.choices.thinkingMode ?? "",
      sourceIds: current?.choices.sourceIds ?? null,
    },
    sourceIds: current?.choices.unavailableSourceCount ? [...ids, UNAVAILABLE_SOURCE] : ids,
    selectModel: (id: string) => {
      if (id !== current?.choices.modelConfigRef) current?.change({ modelConfigRef: id, thinkingMode: null });
    },
    selectThinkingMode: (mode: string) => current?.change({ modelConfigRef: effective?.modelConfigRef, thinkingMode: mode }),
    selectSources: (selected: string[]) => {
      if (selected.includes(UNAVAILABLE_SOURCE)) onError("composerSources.selectionUnavailable");
      else current?.change({ sourceIds: [...selected].sort() });
    },
  };
}
