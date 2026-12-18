import { useEffect, useState } from "react";
import Login from "../pages/Login";
import { BACKEND_ORIGIN } from "../api/backend";
import { useAuthStore } from "../store/auth";
import BackendSettings from "./BackendSettings";
import { OpenSettingsContext } from "./settingsContext";

/**
 * Gates the app on the auth check and owns the backend-settings dialog.
 *
 * The dialog is rendered here at the top level, outside the `status` switch,
 * on purpose: the auth check runs against the *old* backend and times out
 * while the user is typing a new address into the dialog. That flips
 * `status` from "checking" to "anonymous" and swaps the screen below for
 * `<Login />`. Had the dialog lived inside the checking branch it would be
 * unmounted with it, taking the half-typed address with it. Keeping it here
 * means it survives every status transition until the user closes it or
 * saves (which reloads the page).
 */
export default function AuthGuard({ children }: { children: React.ReactNode }) {
  const status = useAuthStore((state) => state.status);
  const check = useAuthStore((state) => state.check);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const openSettings = () => setSettingsOpen(true);
  const closeSettings = () => setSettingsOpen(false);

  useEffect(() => {
    void check();
    const handleUnauthorized = () => useAuthStore.setState({ status: "anonymous" });
    window.addEventListener("augentia:unauthorized", handleUnauthorized);
    return () => window.removeEventListener("augentia:unauthorized", handleUnauthorized);
  }, [check]);

  return (
    <OpenSettingsContext.Provider value={openSettings}>
      {status === "checking" && (
        // The only thing on the page while the check is in flight. A backend
        // that never answers keeps us here for the request timeout, so this
        // screen needs its own way into the settings dialog.
        <div className="flex min-h-screen items-center justify-center bg-gray-950 px-4 text-sm text-gray-500">
          <div className="w-full max-w-sm rounded-xl border border-gray-800 bg-gray-900 p-6 text-center shadow-xl">
            <p className="text-gray-400">正在连接后端并检查登录状态…</p>
            <p className="mt-2 font-mono break-all text-xs text-gray-500">{BACKEND_ORIGIN}</p>
            <p className="mt-4 text-xs text-gray-600">
              如果一直停在这里，说明这个地址没有响应（后端没启动、地址写错，或网络不通）。
              可以切换后端地址，或稍后重新检查。
            </p>
            <div className="mt-5 flex justify-center gap-2">
              <button
                type="button"
                onClick={() => void check()}
                className="rounded-lg bg-gray-800 px-3 py-1.5 text-xs text-gray-300 hover:bg-gray-700"
              >
                重新检查
              </button>
              <button
                type="button"
                onClick={openSettings}
                className="rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500"
              >
                切换后端
              </button>
            </div>
          </div>
        </div>
      )}

      {status === "anonymous" && <Login onOpenSettings={openSettings} />}

      {status === "authenticated" && children}

      {settingsOpen && <BackendSettings onClose={closeSettings} />}
    </OpenSettingsContext.Provider>
  );
}
