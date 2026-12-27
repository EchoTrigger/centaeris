export function chatPreferencesFixture() {
  let choices = { revision: 0, modelConfigRef: null, thinkingMode: null, sourceIds: null };
  return options => {
    if (options?.method === "PATCH") {
      const input = JSON.parse(options.body);
      if (input.revision !== choices.revision) throw new Error("chat_preferences_changed");
      choices = { ...choices, ...input, revision: choices.revision + 1 };
    }
    const { modelConfigRef, thinkingMode, sourceIds } = choices;
    return { ...choices, modelUnavailable: false, unavailableSourceCount: 0, effective: {
      allowModelSwitch: true, allowSourceSwitch: true, modelConfigRef, thinkingMode: thinkingMode ?? (modelConfigRef === "alternate" ? "high" : null),
      sourceIds: sourceIds ?? [],
    } };
  };
}
