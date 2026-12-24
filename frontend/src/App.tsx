import { useCallback, useEffect, useMemo, useState } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useStore } from "./store/sessions";
import { useAuthStore } from "./store/auth";
import { usePluginHostStore } from "./store/pluginHost";
import { BACKEND_ORIGIN } from "./api/backend";
import { useOpenSettings } from "./components/settingsContext";
import ActiveSessionsMenu from "./components/ActiveSessionsMenu";
import LeftSessionSidebar from "./components/LeftSessionSidebar";
import ToastCenter from "./components/ToastCenter";

// `short` shows on phones, where the full labels do not fit beside the
// brand and the session controls.
const NAV = [
  { to: "/", label: "Agent Registry", short: "Agents", end: true },
  { to: "/sessions", label: "Sessions", short: "Sessions" },
  { to: "/plugins", label: "Plugins", short: "Plugins" },
];

export default function App() {
  const sessions = useStore((s) => s.sessions);
  const authEnabled = useAuthStore((s) => s.authEnabled);
  const logout = useAuthStore((s) => s.logout);
  const setActiveSession = useStore((s) => s.setActiveSession);
  const hydrateSessions = useStore((s) => s.hydrateSessions);
  const sessionCount = Object.keys(sessions).length;
  // Running plugin services, as last seen by the plugin stream (live while a
  // page that uses it is open).
  const hostServices = usePluginHostStore((s) => s.services);
  const runningPlugins = Object.values(hostServices).filter((sv) => sv.status === "running").length;
  // Highlight the session we're viewing (if the current route is a console).
  const match = useLocation().pathname.match(/^\/console\/(.+)$/);
  const currentSessionId = match?.[1];
  // The backend-settings dialog lives in AuthGuard so the checking screen,
  // the login page and this shell share one instance.
  const onOpenSettings = useOpenSettings();
  // Bumped by the phone's top-bar button to ask LeftSessionSidebar to open.
  const [sidebarRequests, setSidebarRequests] = useState(0);
  const openSessions = useCallback(() => setSidebarRequests((n) => n + 1), []);
  // Handed to the pages through the outlet: on a phone console the nav bar
  // that carries the ☰ button is hidden (below), so LiveConsole offers its own.
  const outletContext = useMemo(() => ({ openSessions }), [openSessions]);

  useEffect(() => {
    setActiveSession(currentSessionId ?? null);
  }, [currentSessionId, setActiveSession]);

  // Keep the store's session list fresh for this shell, so the left sidebar
  // works on any page (including a reload straight onto "/" or a console).
  // hydrateSessions is idempotent — it keeps the existing entry objects when
  // nothing changed — so overlapping with the pages' own polls is harmless.
  useEffect(() => {
    hydrateSessions().catch(() => {});
    const timer = setInterval(() => {
      hydrateSessions().catch(() => {});
    }, 5000);
    return () => clearInterval(timer);
  }, [hydrateSessions]);

  return (
    // 100dvh, not 100vh: on a phone the address bar collapses as you scroll,
    // and 100vh would push the composer below the visible viewport.
    <div className="h-[100dvh] overflow-hidden bg-gray-950 text-gray-100 flex flex-col">
      {/* Top nav. A phone console hides it: that page is one conversation and
          brings its own compact header, so the nav would only eat its height.
          Every other page keeps it for navigation. */}
      <nav
        className={`shrink-0 border-b border-gray-800 px-3 py-2 md:px-6 md:py-3 ${
          currentSessionId ? "hidden md:flex" : "flex"
        } flex-wrap items-center gap-x-3 gap-y-1.5 md:gap-6`}
      >
        {/* Phone only: a 12px edge strip is a poor tap target and collides
            with the system back gesture, so the list opens from here. */}
        <button
          type="button"
          data-testid="mobile-sessions-btn"
          aria-label="打开会话列表"
          onClick={() => setSidebarRequests((n) => n + 1)}
          className="shrink-0 rounded border border-gray-700 bg-gray-800 px-2 py-1 text-xs font-medium text-gray-300 hover:bg-gray-700 md:hidden"
        >
          ☰ 会话
        </button>
        <button
          type="button"
          onClick={onOpenSettings}
          title={`设置（后端：${BACKEND_ORIGIN}）`}
          className="shrink-0 font-semibold text-white tracking-tight hover:text-indigo-300 transition-colors"
        >
          Augentia
        </button>
        <div className="flex min-w-0 gap-0.5 md:gap-1">
          {NAV.map(({ to, label, short, end }) => (
            <NavLink
              key={to}
              to={to}
              end={end}
              className={({ isActive }) =>
                `px-2 py-1 md:px-3 md:py-1.5 rounded-lg text-xs md:text-sm transition-colors ${
                  isActive
                    ? "bg-gray-800 text-white"
                    : "text-gray-400 hover:text-white hover:bg-gray-800/50"
                }`
              }
            >
              <span className="md:hidden">{short}</span>
              <span className="hidden md:inline">{label}</span>
              {label === "Sessions" && sessionCount > 0 && (
                <span className="ml-1.5 text-xs bg-indigo-700 text-white px-1.5 py-0.5 rounded-full">
                  {sessionCount}
                </span>
              )}
              {label === "Plugins" && runningPlugins > 0 && (
                <span className="ml-1.5 text-xs bg-green-700 text-white px-1.5 py-0.5 rounded-full">
                  {runningPlugins}
                </span>
              )}
            </NavLink>
          ))}
        </div>
        <div className="ml-auto flex min-w-0 items-center gap-2">
          <ActiveSessionsMenu currentSessionId={currentSessionId} />
          {authEnabled && (
            <button
              type="button"
              onClick={() => void logout()}
              className="rounded-md border border-gray-700 bg-gray-800 px-2.5 py-1 text-xs font-medium text-gray-300 hover:bg-gray-700"
            >
              Logout
            </button>
          )}
        </div>
      </nav>

      {/* Page content */}
      <main className="flex-1 flex flex-col min-h-0 overflow-hidden">
        <Outlet context={outletContext} />
      </main>
      {/* Overlay session switcher; collapsed by default, so it takes no width. */}
      <LeftSessionSidebar openRequest={sidebarRequests} />
      <ToastCenter />
    </div>
  );
}
