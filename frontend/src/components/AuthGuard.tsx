import { useEffect, useState } from "react";
import Login from "../pages/Login";
import { BACKEND_ORIGIN } from "../api/backend";
import { useAuthStore } from "../store/auth";
import BackendSettings from "./BackendSettings";

export default function AuthGuard({ children }: { children: React.ReactNode }) {
  const status = useAuthStore((state) => state.status);
  const check = useAuthStore((state) => state.check);
  // Shown while the auth check is in flight: a backend that never answers
  // keeps us in "checking" for the request timeout, and this screen is the
  // only thing on the page — so it needs its own way into the settings dialog.
  const [settingsOpen, setSettingsOpen] = useState(false);

  useEffect(() => {
    void check();
    const handleUnauthorized = () => useAuthStore.setState({ status: "anonymous" });
    window.addEventListener("augentia:unauthorized", handleUnauthorized);
    return () => window.removeEventListener("augentia:unauthorized", handleUnauthorized);
  }, [check]);

  if (status === "checking") {
    return (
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
              onClick={() => setSettingsOpen(true)}
              className="rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500"
            >
              切换后端
            </button>
          </div>
        </div>
        {settingsOpen && <BackendSettings onClose={() => setSettingsOpen(false)} />}
      </div>
    );
  }

  if (status === "anonymous") {
    return <Login />;
  }

  return <>{children}</>;
}
