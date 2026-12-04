import {
  Blocks, Box, Copy, Focus, GitPullRequest, House, Inbox, Infinity, Layers2, LibraryBig, MousePointer2, Star,
  type LucideIcon,
} from "lucide-react";

type NavigationLink = {
  id: string;
  label: string;
  icon: LucideIcon;
  path: string;
  descendants?: boolean;
  activeBelow?: string;
};

export function workspaceAgentPath(workspaceId: string) {
  return `/w/${encodeURIComponent(workspaceId)}/app`;
}

export const EXTENSIONS_NAVIGATION_ITEM = {
  id: "extensions", label: "extensions.title", icon: Blocks, path: "/extensions",
} as const;

export const PRIMARY_NAVIGATION_ITEMS = [
  { id: "inbox", label: "work.inbox", icon: Inbox, path: "/work/inbox" },
  { id: "myIssues", label: "work.myIssues", icon: Focus, path: "/work" },
  { id: "reviews", label: "work.reviews", icon: GitPullRequest, path: "/work/reviews" },
  { id: "agent", label: "shellSidebar.agent", icon: MousePointer2, path: "/app", activeBelow: "/sessions/" },
  { id: "library", label: "libraryObjectRoute.library", icon: LibraryBig, path: "/library", descendants: true },
  EXTENSIONS_NAVIGATION_ITEM,
] as const satisfies readonly NavigationLink[];

export const FAVORITES_NAVIGATION_ITEM = { id: "favorites", label: "work.favorites", icon: Star } as const;

export const TEAM_NAVIGATION_ITEMS = [
  { id: "teamHome", label: "work.home", icon: House, path: "/work/home" },
  { id: "teamIssues", label: "work.issues", icon: Copy, path: "/work/tasks", descendants: true },
  { id: "teamProjects", label: "work.projects", icon: Box, path: "/work/projects", descendants: true },
  { id: "teamViews", label: "work.views", icon: Layers2, path: "/work/views" },
  { id: "teamLoops", label: "work.loops", icon: Infinity, path: "/work/loops" },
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
