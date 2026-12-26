import { redirect, redirectDocument, type LoaderFunctionArgs } from "react-router";
import { ApiError, apiJson, isAuthenticationRequired } from "../api";
import { startExternalSignIn } from "../components/externalSignIn";
import { requireLoginUser } from "../loginSessions";
import { loginLoader } from "./InstallRoute";

export async function providerLoginLoader({ params, request }: LoaderFunctionArgs) {
  const setup = await loginLoader({ request });
  if (setup) return setup;
  const { signal } = request;
  const id = params.providerId;
  const unavailable = "/login?ssoError=sso_provider_unavailable";
  if (!id || !/^[a-z][a-z0-9_-]{0,63}$/.test(id)) return redirect(unavailable);

  try {
    requireLoginUser(await apiJson("/api/me", { signal, cache: "no-store" }));
    return redirect("/");
  } catch (error) {
    signal.throwIfAborted();
    if (!isAuthenticationRequired(error)) return redirect(unavailable);
  }

  try {
    // The portal starts one sign-in. Its callback cannot point back to this loader.
    const destination = await startExternalSignIn(id, "/", false, signal);
    signal.throwIfAborted();
    return redirectDocument(destination);
  } catch (error) {
    signal.throwIfAborted();
    if (error instanceof ApiError && error.message === "sso_already_authenticated") return redirect("/");
    return redirect(unavailable);
  }
}
