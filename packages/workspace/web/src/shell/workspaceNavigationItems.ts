type NavigationLink = {
  id: string;
  label: string;
  path: string;
  descendants?: boolean;
  activeBelow?: string;
};

export function workspaceAgentPath(workspaceId: string) {
  return `/w/${encodeURIComponent(workspaceId)}/app`;
}

export const EXTENSIONS_NAVIGATION_ITEM = {
  id: "extensions", label: "extensions.title", path: "/extensions",
} as const;

export const PRIMARY_NAVIGATION_ITEMS = [
  { id: "agent", label: "shellSidebar.agent", path: "/app", activeBelow: "/sessions/" },
  { id: "library", label: "libraryObjectRoute.library", path: "/library", descendants: true },
  EXTENSIONS_NAVIGATION_ITEM,
] as const satisfies readonly NavigationLink[];

export type WorkspaceFeatureId = (typeof PRIMARY_NAVIGATION_ITEMS)[number]["id"];

// Persisted sidebar selections can contain former prototype entries.
const legacyIds = ["inbox", "myIssues", "reviews", "favorites", "teamHome", "teamIssues", "teamProjects", "teamViews", "teamLoops"] as const;
export type WorkspaceNavigationItemId = WorkspaceFeatureId | (typeof legacyIds)[number];
const featureIds = new Set<unknown>(PRIMARY_NAVIGATION_ITEMS.map(item => item.id));
const navigationIds = new Set<unknown>([...featureIds, ...legacyIds]);
export const DEFAULT_NAVIGATION_ITEMS: readonly WorkspaceFeatureId[] = ["agent", "library"];

export function isWorkspaceNavigationItems(value: unknown): value is WorkspaceNavigationItemId[] | null {
  return value === null || (Array.isArray(value)
    && value.every((id) => navigationIds.has(id))
    && new Set(value).size === value.length);
}

export function isWorkspaceFeatureItems(value: unknown): value is WorkspaceFeatureId[] | null {
  return value === null || (isWorkspaceNavigationItems(value) && value !== null
    && value.includes("agent") && value.every(id => featureIds.has(id)));
}

type FeatureScope = { featureItems: WorkspaceFeatureId[] | null };

export function canUseFeature(workspace: FeatureScope, key: WorkspaceFeatureId) {
  return workspace.featureItems === null || workspace.featureItems.includes(key);
}

export function dockDestination(workspace: FeatureScope, base: string, last: string | null) {
  const pages = PRIMARY_NAVIGATION_ITEMS.filter(item => item.id !== "agent" && canUseFeature(workspace, item.id));
  const pathname = last?.split(/[?#]/, 1)[0];
  if (pages.some(({ path }) => pathname === base + path ||
      (path === "/library" && pathname?.startsWith(base + path + "/")))) return last;
  return pages.length ? base + pages[0].path : null;
}
