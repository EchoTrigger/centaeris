import {
  Blocks, Box, Copy, Focus, GitPullRequest, House, Inbox, Infinity, Layers2, LibraryBig, MousePointer2, Star,
  type LucideIcon,
} from "lucide-react";
import type { WorkspaceNavigationItemId } from "./workspaceNavigationItems";

export const WORKSPACE_NAVIGATION_ICONS = {
  inbox: Inbox,
  myIssues: Focus,
  reviews: GitPullRequest,
  agent: MousePointer2,
  library: LibraryBig,
  extensions: Blocks,
  favorites: Star,
  teamHome: House,
  teamIssues: Copy,
  teamProjects: Box,
  teamViews: Layers2,
  teamLoops: Infinity,
} satisfies Record<WorkspaceNavigationItemId, LucideIcon>;
