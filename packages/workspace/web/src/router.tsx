import { useWorkspaceDocumentIdentity } from "./shell/useWorkspaceDocumentIdentity";
import { clearWorkspaceIdentityCache } from "./shell/workspaceIdentityCache";
import { WorkspaceSearchHistory } from "./shell/workspaceSearchState";
import { catalogAllowed, workspaceAgentPath } from "./shell/workspaceNavigationItems";

import { useTranslation } from "./i18n";
import { useEffect, useState } from "react";
import { Navigate, Outlet, useParams, createBrowserRouter, redirect, redirectDocument, useLoaderData, useLocation, useRevalidator, useRouteLoaderData } from "react-router";
import { ApiError, apiJson, hasAuthenticationRequiredHandler, isAuthenticationRequired, requireWorkspaces, type WorkspaceSummary } from "./api";
import { SessionExpiredDialog } from "./components/SessionExpiredDialog";
import { requireLoginUser } from "./loginSessions";
import { resumeExternalLogin, safeReturnTo, watchLoginExpiry } from "./sessionExpiry";
import LibraryObjectRoute from "./routes/LibraryObjectRoute";
import LibraryRoute from "./routes/LibraryRoute";
import ExtensionsRoute from "./routes/ExtensionsRoute";
import InstallRoute, { installLoader, loginLoader } from "./routes/InstallRoute";
import LoginRoute from "./routes/LoginRoute";
import { providerLoginLoader } from "./routes/providerLogin";
import { ForgotPasswordRoute, ResetPasswordRoute } from "./routes/PasswordResetRoute";
import InvitationActivationRoute from "./routes/InvitationActivationRoute";
import SettingsRoute from "./routes/SettingsRoute";
import WorkspaceChooserRoute from "./routes/WorkspaceChooserRoute";
import WorkspaceHomeRoute from "./routes/WorkspaceHomeRoute";
import TrashSessionRoute from "./routes/TrashSessionRoute";
import WorkPrototypeRoute from "./work/WorkPrototypeRoute";

export type AuthenticatedUser = ReturnType<typeof requireLoginUser>;

export type AuthLoaderData = { user: AuthenticatedUser };
export type SessionSummary = { id: string; workspaceId: string; status: string; title: string };
export type WorkspaceLoaderData = {
  workspace: WorkspaceSummary;
  workspaces: WorkspaceSummary[];
  selectedSession: SessionSummary | null;
};
export type AccountSettingsLoaderData = {
  workspace: WorkspaceSummary | null;
  workspaces: WorkspaceSummary[];
};

let lastAuthLoaderData: AuthLoaderData | undefined;

function workspacePreferenceKey(userId: string) {
  return `centaeris:last-workspace:${userId}`;
}

function readWorkspacePreference(userId: string) {
  try {
    return window.localStorage.getItem(workspacePreferenceKey(userId));
  } catch {
    return null;
  }
}

function WorkspaceEntry() {
  useTranslation();
  const { workspaces } = useLoaderData() as { workspaces: WorkspaceSummary[] };
  const { user } = useRouteLoaderData("authenticated") as AuthLoaderData;
  const location = useLocation();
  const rememberedId = readWorkspacePreference(user.id);
  const destination = workspaces.length === 1
    ? workspaces[0]
    : workspaces.find((workspace) => workspace.id === rememberedId);

  if (destination) {
    return <Navigate
      replace
      state={location.state}
      to={workspaceAgentPath(destination.id)}
    />;
  }
  return <WorkspaceChooserRoute />;
}

function CatalogAccess({ area }: { area: "work" | "library" | "extensions" }) {
  const { workspace } = useRouteLoaderData("workspace") as WorkspaceLoaderData;
  const params = useParams();
  if (!catalogAllowed(workspace, area + "/" + (params["*"] ?? ""))) {
    return <Navigate replace to={workspaceAgentPath(workspace.id)} />;
  }
  if (area === "work") return <WorkPrototypeRoute />;
  if (area === "library") return <LibraryRoute embedded />;
  return <ExtensionsRoute />;
}

function WorkspaceLayout() {
  useTranslation();
  const { user } = useRouteLoaderData("authenticated") as AuthLoaderData;
  const { workspace } = useLoaderData() as WorkspaceLoaderData;
  useWorkspaceDocumentIdentity(workspace);

  useEffect(() => {
    try {
      window.localStorage.setItem(workspacePreferenceKey(user.id), workspace.id);
    } catch {
      // Navigation preferences are optional; membership remains the authority.
    }
  }, [user.id, workspace.id]);

  return <WorkspaceSearchHistory key={`${user.id}:${workspace.id}`}><Outlet /></WorkspaceSearchHistory>;
}

function RootLayout() {
  useTranslation();
  const [sessionExpired, setSessionExpired] = useState(false);
  const auth = useRouteLoaderData("authenticated") as AuthLoaderData | undefined;
  const revalidator = useRevalidator();

  useEffect(() => {
    if (!auth?.user) return undefined;
    return watchLoginExpiry(auth.user, () => setSessionExpired(true));
  }, [auth?.user]);

  useEffect(() => {
    if (!auth?.user) { setSessionExpired(false); clearWorkspaceIdentityCache(); }
  }, [auth?.user]);

  return <>
    <Outlet />
    <SessionExpiredDialog
      open={sessionExpired}
      user={auth?.user}
      onReauthenticated={async () => {
        requireLoginUser(await apiJson("/api/me"));
        await revalidator.revalidate();
      }}
      onContinue={() => setSessionExpired(false)}
    />
  </>;
}

function RouteLoading() {
  return <main className="routeLoading" aria-busy />;
}

function RouteError() {
  const { t } = useTranslation();
  return <main className="routeError" role="alert">
    <h1>{t("router.thisPageCouldNotBeLoaded")}</h1>
    <p>{t("router.ifReloadingDoesNotHelpReturnToYourWorkspaces")}</p>
    <div className="routeErrorActions">
      <button type="button" onClick={() => window.location.reload()}>{t("router.reloadPage")}</button>
      <a href="/workspaces">{t("router.backToWorkspaces")}</a>
    </div>
  </main>;
}

async function authLoader({ request }: { request: Request }): Promise<AuthLoaderData> {
  try {
    lastAuthLoaderData = { user: requireLoginUser(await apiJson("/api/me", { signal: request.signal })) };
    return lastAuthLoaderData;
  } catch (error) {
    if (error instanceof ApiError && error.status === 403 && error.message === "installation_required") throw redirect("/install");
    if (isAuthenticationRequired(error)) {
      if (lastAuthLoaderData && hasAuthenticationRequiredHandler()) return lastAuthLoaderData;
      const next = safeReturnTo(request.url);
      const destination = await resumeExternalLogin(error.expiredProviderId, next, request.signal);
      if (destination) throw redirectDocument(destination);
      const query = new URLSearchParams({ next });
      if (error.expiredProviderId) query.set("ssoError", "sso_authorization_failed");
      throw redirect(`/login?${query}`);
    }
    throw error;
  }
}

async function workspacesLoader({ request }: { request: Request }) {
  const result = await apiJson<{ workspaces: unknown }>("/api/workspaces", { signal: request.signal });
  return { workspaces: requireWorkspaces(result.workspaces) };
}

async function accountSettingsLoader({ request }: { request: Request }): Promise<AccountSettingsLoaderData> {
  const result = await apiJson<{ workspaces: unknown }>("/api/workspaces", { signal: request.signal });
  const workspaces = requireWorkspaces(result.workspaces);
  const workspaceIds = new URL(request.url).searchParams.getAll("workspaceId");
  if (workspaceIds.length > 1 || (workspaceIds.length === 1 && !workspaceIds[0])) {
    throw new Error("workspace_context_invalid");
  }
  if (!workspaceIds.length) return { workspace: null, workspaces };
  const workspace = workspaces.find((item) => item.id === workspaceIds[0]);
  if (!workspace) throw new Error("workspace_context_invalid");
  return { workspace, workspaces };
}

async function workspaceLoader({ params, request }: { params: { workspaceId?: string; sessionId?: string }; request: Request }): Promise<WorkspaceLoaderData> {
  const workspaceId = params.workspaceId || "";
  const result = await apiJson<{ workspaces: unknown }>("/api/workspaces", { signal: request.signal });
  const workspaces = requireWorkspaces(result.workspaces);
  const workspace = workspaces.find((item) => item.id === workspaceId);
  if (!workspace) throw redirect("/workspaces");
  try {
    const url = new URL(request.url);
    const base = `/w/${encodeURIComponent(workspaceId)}`;
    const sessionId = url.pathname.startsWith(`${base}/sessions/`) ? params.sessionId : null;
    let selectedSession: SessionSummary | null = null;
    if (sessionId) {
      const result = await apiJson<{ session: SessionSummary }>(`/api/sessions/${encodeURIComponent(sessionId)}`, { signal: request.signal });
      if (result.session.id !== sessionId || result.session.workspaceId !== workspaceId || result.session.status !== "active") throw new Error("session_identity_invalid");
      selectedSession = result.session;
    }
    return { workspace, workspaces, selectedSession };
  } catch (error) {
    if (error instanceof ApiError && error.status === 409 && error.message === "session_archived") {
      throw redirect(`/w/${encodeURIComponent(workspaceId)}/settings/archive`);
    }
    if (error instanceof ApiError && error.status === 404) throw redirect("/workspaces");
    throw error;
  }
}

export function createRouter() {
  return createBrowserRouter([
    {
      Component: RootLayout,
      ErrorBoundary: RouteError,
      HydrateFallback: RouteLoading,
      children: [
        { path: "install", loader: installLoader, Component: InstallRoute },
        { path: "login", loader: loginLoader, Component: LoginRoute },
        { path: "login/:providerId", loader: providerLoginLoader, Component: LoginRoute },
        { path: "forgot-password", Component: ForgotPasswordRoute },
        { path: "reset-password", Component: ResetPasswordRoute },
        { path: "activate", Component: InvitationActivationRoute },
        {
          id: "authenticated",
          loader: authLoader,
          ErrorBoundary: RouteError,
          children: [
            {
              index: true,
              loader: workspacesLoader,
              Component: WorkspaceEntry,
            },
            { path: "workspaces", loader: workspacesLoader, Component: WorkspaceEntry },
            ...["general", "preferences", "security", "identity-providers"].map((section) => ({ path: `settings/${section}`, loader: accountSettingsLoader, Component: SettingsRoute })),
            {
              id: "workspace",
              path: "w/:workspaceId",
              loader: workspaceLoader,
              shouldRevalidate: ({ currentParams, nextParams, defaultShouldRevalidate }) => defaultShouldRevalidate || currentParams.sessionId !== nextParams.sessionId,
              Component: WorkspaceLayout,
              children: [
                { index: true, loader: ({ params }) => redirect(workspaceAgentPath(params.workspaceId || "")) },
                {
                  Component: WorkspaceHomeRoute,
                  children: [
                    { path: "app", element: <></> },
                    { path: "work/*", element: <CatalogAccess area="work" /> },
                    { path: "sessions/:sessionId", element: <></> },
                    { path: "library", loader: ({ request, params }) => new URL(request.url).searchParams.get("view") === "skills"
                      ? redirect(`/w/${encodeURIComponent(params.workspaceId || "")}/extensions?view=skills`) : null, element: <CatalogAccess area="library" />, children: [
                        { path: ":libraryObjectId", element: <LibraryObjectRoute embedded inline /> },
                      ] },
                    { path: "extensions", element: <CatalogAccess area="extensions" /> },
                    { path: "settings/navigation", loader: ({ params }) => redirect(workspaceAgentPath(params.workspaceId || "")) },
                    ...["preferences", "security", "identity-providers", "general", "workspace-profile", "plugins", "members", "groups", "models", "environment", "developer", "archive"].map((section) => ({ path: `settings/${section}`, Component: SettingsRoute })),
                  ],
                },
                { path: "trash/sessions/:sessionId", Component: TrashSessionRoute },
                { path: "settings", loader: ({ params }) => redirect(`/w/${encodeURIComponent(params.workspaceId || "")}/settings/general`) },
              ],
            },
          ],
        },
      ],
    },
  ]);
}
