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
  { id: "inbox", label: "work.inbox", path: "/work/inbox" },
  { id: "myIssues", label: "work.myIssues", path: "/work" },
  { id: "reviews", label: "work.reviews", path: "/work/reviews" },
  { id: "agent", label: "shellSidebar.agent", path: "/app", activeBelow: "/sessions/" },
  { id: "library", label: "libraryObjectRoute.library", path: "/library", descendants: true },
  EXTENSIONS_NAVIGATION_ITEM,
] as const satisfies readonly NavigationLink[];

export const FAVORITES_NAVIGATION_ITEM = { id: "favorites", label: "work.favorites" } as const;

export const TEAM_NAVIGATION_ITEMS = [
  { id: "teamHome", label: "work.home", path: "/work/home" },
  { id: "teamIssues", label: "work.issues", path: "/work/tasks", descendants: true },
  { id: "teamProjects", label: "work.projects", path: "/work/projects", descendants: true },
  { id: "teamViews", label: "work.views", path: "/work/views" },
  { id: "teamLoops", label: "work.loops", path: "/work/loops" },
] as const satisfies readonly NavigationLink[];

export const NAVIGATION_SETTINGS_GROUPS = [
  { label: "shellSidebar.mainView", items: [...PRIMARY_NAVIGATION_ITEMS, FAVORITES_NAVIGATION_ITEM] },
  { label: "work.yourTeams", items: TEAM_NAVIGATION_ITEMS },
] as const;

export type WorkspaceNavigationItemId = (typeof NAVIGATION_SETTINGS_GROUPS)[number]["items"][number]["id"];

const navigationItemIds = new Set<unknown>(NAVIGATION_SETTINGS_GROUPS.flatMap(
  ({ items }) => items.map(({ id }) => id),
));

export const DEFAULT_NAVIGATION_ITEMS: readonly WorkspaceNavigationItemId[] = ["agent", "library", "favorites"];

export function isWorkspaceNavigationItems(value: unknown): value is WorkspaceNavigationItemId[] | null {
  return value === null || (Array.isArray(value)
    && value.every((id) => navigationItemIds.has(id))
    && new Set(value).size === value.length);
}

/** Feature access is resolved by the server. A legacy menu only affects the sidebar. */
type FeatureScope = { featureItems: WorkspaceNavigationItemId[] | null };

export function canUseFeature(workspace: FeatureScope, key: WorkspaceNavigationItemId) {
  return workspace.featureItems === null || workspace.featureItems.includes(key);
}

export function catalogAllowed(workspace: FeatureScope, path: string) {
  if (workspace.featureItems === null) return true;
  const [area, page, detail] = path.split(/[?#]/, 1)[0].split("/").filter(Boolean);
  if (area === "library" || area === "extensions") return canUseFeature(workspace, area);
  if (area !== "work") return false;
  if ((page === "tasks" || page === "mine") && detail) {
    return canUseFeature(workspace, "myIssues") || canUseFeature(workspace, "teamIssues");
  }
  const route = page && page !== "mine" ? `/work/${page}` : "/work";
  return [...PRIMARY_NAVIGATION_ITEMS, ...TEAM_NAVIGATION_ITEMS].some(
    item => item.path === route && canUseFeature(workspace, item.id),
  );
}

export function dockDestination(workspace: FeatureScope, base: string, last: string | null) {
  if (last?.startsWith(base + "/") && catalogAllowed(workspace, last.slice(base.length))) return last;
  if (canUseFeature(workspace, "myIssues")) return base + "/work";
  const page = [...PRIMARY_NAVIGATION_ITEMS, ...TEAM_NAVIGATION_ITEMS].find(
    item => item.id !== "agent" && canUseFeature(workspace, item.id),
  );
  return page ? base + page.path : null;
}
