export function recommendedEffort(modes) {
  if (modes.includes("high")) return "high";
  const enabled = modes.filter(mode => mode !== "none");
  // Providers list efforts in ascending order. Prefer the lower middle on ties.
  return enabled[Math.floor((enabled.length - 1) / 2)] ?? null;
}
