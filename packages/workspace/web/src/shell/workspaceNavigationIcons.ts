import { Blocks, LibraryBig, MousePointer2, type LucideIcon } from "lucide-react";
import type { WorkspaceFeatureId } from "./workspaceNavigationItems";

export const WORKSPACE_NAVIGATION_ICONS = {
  agent: MousePointer2,
  library: LibraryBig,
  extensions: Blocks,
} satisfies Record<WorkspaceFeatureId, LucideIcon>;
